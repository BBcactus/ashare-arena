"""会话摘要真库契约：登记 → worker 消费 → 只写新增区间 → 幂等/乱序/失败退避。

为什么要真库：水位是 `UPDATE ... RETURNING` + `FOR UPDATE SKIP LOCKED`，幂等靠唯一索引，
假仓储只能验证「调没调」，验证不了并发下的区间推进与去重。库连不上整文件 skip。
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from itertools import pairwise
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.agent.application.conversation_search import SearchConversations
from app.agent.application.memory_search import SearchMemoryFiles
from app.agent.application.prompt_snapshot import _recall_section
from app.agent.application.session_digest import (
    EnqueueSessionDigest,
    ListSessionDigests,
    RetrySessionDigest,
    RunSessionDigests,
)
from app.agent.domain.session_digest import DEFAULT_DIGEST_TOKENS, MAX_DIGEST_TOKENS
from app.agent.domain.session_recall import RecallMessage, render_recall_block
from app.agent.infrastructure.models import ChatMessage as ChatRow
from app.agent.infrastructure.session_digest_repository import SqlSessionDigestRepository
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.agent.listener.prompt import (
    QUIET_BACKLOG_TITLE,
    build_prompt_sections,
    render,
    wake_context,
)
from app.shared.events.infrastructure.models import RunRecord as RunRecordRow
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_cn
from tests.identity_fixtures import agent_uuid

LOOP_SCOPE = "session"
PROBE_AGENT_ID = agent_uuid(993281)
PROBE_AGENT_2 = agent_uuid(993282)


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def db() -> AsyncIterator[None]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"会话摘要真库契约需要 Postgres：{exc}")
    await _cleanup()
    yield
    await _cleanup()


async def _cleanup() -> None:
    async with session_scope() as session:
        for agent_id in (PROBE_AGENT_ID, PROBE_AGENT_2):
            await session.execute(
                text("delete from agent_session_digest_item where agent_id = :a"),
                {"a": agent_id},
            )
            await session.execute(
                text("delete from agent_session_digest where agent_id = :a"), {"a": agent_id}
            )
            await session.execute(
                text("delete from agent_memory_file where agent_id = :a"), {"a": agent_id}
            )
            await session.execute(
                text("delete from chat_message where agent_id = :a"), {"a": agent_id}
            )
            await session.execute(
                text("delete from run_record where agent_id = :a"), {"a": agent_id}
            )


async def _seed_run_context(
    agent_id=PROBE_AGENT_ID,
    *,
    context_size: int | None,
    started_at=None,
) -> int:
    """写一条运行记录：`context_size` 模拟执行端/ACP 实报的 provider 上下文窗口。"""
    async with session_scope() as session:
        row = RunRecordRow(
            agent_id=agent_id,
            session_id=f"probe-digest-{agent_id}",
            state="ok",
            context_size=context_size,
            context_source="acp_usage_update" if context_size is not None else None,
            started_at=started_at or now_cn(),
        )
        session.add(row)
        await session.flush()
        return row.id


async def _seed(role: str, content: str, *, agent_id=PROBE_AGENT_ID, recalled: bool = False) -> int:
    async with session_scope() as session:
        row = ChatRow(agent_id=agent_id, role=role, content=content)
        if recalled:
            row.recalled_at = now_cn()
        session.add(row)
        await session.flush()
        return row.id


async def _state(line: str = ""):
    async with session_scope() as session:
        return await SqlSessionDigestRepository(session).get_state(PROBE_AGENT_ID, line)


async def _run() -> dict:
    return await RunSessionDigests(SqlSessionDigestRepository).execute()


async def test_worker_writes_session_digest_and_advances_watermark(db: None) -> None:
    first = await _seed("user", "上次说好跌破 10 日线就减仓，明天记得提醒我")
    await _seed("agent", "结论：跌破 10 日线减仓一半，明天盘前提醒")
    await _seed("system", "心跳日志不该进摘要")
    last = await _seed("user", "这条不算数了", recalled=True)

    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, line="", cutoff_seq=last
        )

    stats = await _run()
    assert stats["due"] == 1 and stats["written"] == 1

    state = await _state()
    assert state is not None
    assert state.last_seq == last
    assert state.pending_to_seq is None
    assert state.state == "idle"
    assert state.last_digest_path

    async with session_scope() as session:
        file_row = await SqlAgentRepository(session).get_memory_file(
            PROBE_AGENT_ID, state.last_digest_path
        )
    assert file_row is not None
    content = file_row.content
    assert "上次说好跌破 10 日线" in content
    assert "结论：跌破 10 日线减仓一半" in content
    assert "心跳日志不该进摘要" not in content
    assert "已撤回：1 条" in content
    assert "这条不算数了" not in content
    # 区间口径是开区间 (last_seq, cutoff]：首次摘要从 seq 1 起，不按首条消息号裁
    assert f"range: 1-{last}" in content
    assert f"seq {first}" in content
    # 预算按估算 token，不再是硬编码 2KB；默认预算由 scripts.benchmark_digest_budget 实测。
    from app.agent.domain.session_digest import DEFAULT_DIGEST_TOKENS, estimate_tokens

    assert estimate_tokens(content) <= DEFAULT_DIGEST_TOKENS
    assert len(content.encode("utf-8")) <= 4096
    assert f"budget_tokens: {DEFAULT_DIGEST_TOKENS}" in content

    # 摘要文件在记忆文件视图里可显式查，但默认主题检索/唤醒索引排除它
    async with session_scope() as session:
        repo = SqlAgentRepository(session)
        session_hits = await SearchMemoryFiles(repo).execute(
            PROBE_AGENT_ID, q="跌破", source="session", limit=10
        )
        topic_hits = await SearchMemoryFiles(repo).execute(
            PROBE_AGENT_ID, q="跌破", source="topic", limit=10
        )
    assert session_hits["count"] >= 1
    assert all(item["path"].startswith("memory/session/") for item in session_hits["items"])
    assert all(not item["path"].startswith("memory/session/") for item in topic_hits["items"])


async def test_worker_uses_observed_provider_context_for_digest_budget(db: None) -> None:
    """生产 worker：用 run_record 最新非空实报窗口，1,000,000/828,400 都按 1% 夹到 1536。"""
    await _seed("user", "A 的问题")
    cutoff_a = await _seed("agent", "A 的回答")
    await _seed("user", "B 的问题", agent_id=PROBE_AGENT_2)
    cutoff_b = await _seed("agent", "B 的回答", agent_id=PROBE_AGENT_2)

    now = now_cn()
    # 旧窗口 131072（单独假设得 1310）→ 新窗口 1,000,000（1536）；更新的 NULL 观测不盖掉已报值。
    await _seed_run_context(
        PROBE_AGENT_ID, context_size=131_072, started_at=now - timedelta(minutes=10)
    )
    await _seed_run_context(
        PROBE_AGENT_ID, context_size=1_000_000, started_at=now - timedelta(minutes=2)
    )
    await _seed_run_context(PROBE_AGENT_ID, context_size=None, started_at=now)
    await _seed_run_context(PROBE_AGENT_2, context_size=828_400, started_at=now)

    for agent_id, cutoff in ((PROBE_AGENT_ID, cutoff_a), (PROBE_AGENT_2, cutoff_b)):
        async with session_scope() as session:
            await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
                agent_id=agent_id, line="", cutoff_seq=cutoff
            )
    stats = await _run()
    assert stats["due"] == 2 and stats["written"] == 2

    async with session_scope() as session:
        repo = SqlSessionDigestRepository(session)
        assert await repo.latest_provider_context_tokens(PROBE_AGENT_ID) == 1_000_000
        assert await repo.latest_provider_context_tokens(PROBE_AGENT_2) == 828_400
        for agent_id in (PROBE_AGENT_ID, PROBE_AGENT_2):
            state = await repo.get_state(agent_id, "")
            assert state is not None and state.last_digest_path
            file_row = await SqlAgentRepository(session).get_memory_file(
                agent_id, state.last_digest_path
            )
            assert file_row is not None
            assert f"budget_tokens: {MAX_DIGEST_TOKENS}" in file_row.content
            assert "budget_policy: fact-priority-v2" in file_row.content


async def test_worker_defaults_budget_when_context_window_not_observed(db: None) -> None:
    await _seed("user", "没有窗口观测的问题")
    cutoff = await _seed("agent", "回答")
    await _seed_run_context(PROBE_AGENT_ID, context_size=None)
    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, line="", cutoff_seq=cutoff
        )
    stats = await _run()
    assert stats["written"] == 1

    state = await _state()
    assert state is not None and state.last_digest_path
    async with session_scope() as session:
        file_row = await SqlAgentRepository(session).get_memory_file(
            PROBE_AGENT_ID, state.last_digest_path
        )
    assert file_row is not None
    assert f"budget_tokens: {DEFAULT_DIGEST_TOKENS}" in file_row.content


async def test_redaction_rewrite_keeps_observed_provider_context_budget(db: None) -> None:
    secret = "撤回前的原话 token-after-provider-context"
    first = await _seed("user", secret)
    cutoff = await _seed("agent", "好的，我记下了")
    await _seed_run_context(PROBE_AGENT_ID, context_size=1_000_000)
    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, line="", cutoff_seq=cutoff
        )
    assert (await _run())["written"] == 1
    state = await _state()
    assert state is not None and state.last_digest_path
    digest_path = state.last_digest_path

    async with session_scope() as session:
        before = await SqlAgentRepository(session).get_memory_file(PROBE_AGENT_ID, digest_path)
    assert before is not None
    assert f"budget_tokens: {MAX_DIGEST_TOKENS}" in before.content

    async with session_scope() as session:
        await SqlAgentRepository(session).recall_chat_message(
            message_id=first, at=now_cn(), recalled_by="owner"
        )
        await SqlSessionDigestRepository(session).redact_private_message(
            agent_id=PROBE_AGENT_ID, seq=first, now=now_cn()
        )

    async with session_scope() as session:
        after = await SqlAgentRepository(session).get_memory_file(PROBE_AGENT_ID, digest_path)
    assert after is not None
    assert secret not in after.content
    assert "已撤回：1 条" in after.content
    assert f"budget_tokens: {MAX_DIGEST_TOKENS}" in after.content


async def test_rerun_is_idempotent_and_only_new_range_is_digested(db: None) -> None:
    await _seed("user", "第一轮的问题")
    cutoff1 = await _seed("agent", "第一轮的回答")
    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, line="", cutoff_seq=cutoff1
        )
    assert (await _run())["written"] == 1

    # 重投/重启：同区间不再写第二份
    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, line="", cutoff_seq=cutoff1
        )
    assert (await _run())["due"] == 0

    await _seed("user", "第二轮的问题")
    cutoff2 = await _seed("agent", "第二轮的回答")
    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, line="", cutoff_seq=cutoff2
        )
    assert (await _run())["written"] == 1

    async with session_scope() as session:
        items = await SqlSessionDigestRepository(session).list_items(PROBE_AGENT_ID, line="", limit=10)
    assert len(items) == 2
    starts = sorted(item.start_seq for item in items)
    assert starts == [1, cutoff1 + 1]
    statuses = {item.start_seq: item.status for item in items}
    # 两段区间互不重叠：第二段不能把第一段误标成 superseded。
    assert statuses[1] == "active"
    assert statuses[cutoff1 + 1] == "active"
    async with session_scope() as session:
        state = await SqlSessionDigestRepository(session).get_state(PROBE_AGENT_ID, "")
    assert state is not None and state.superseded_count == 0
    # 第二份只覆盖新增区间，不重放第一轮
    async with session_scope() as session:
        latest = await SqlSessionDigestRepository(session).get_item(
            PROBE_AGENT_ID, max(items, key=lambda i: i.end_seq).path
        )
    assert latest is not None
    assert "第二轮的问题" in latest.content
    assert "第一轮的问题" not in latest.content


async def test_empty_range_skips_without_writing(db: None) -> None:
    await _seed("system", "只有系统消息")
    cutoff = await _seed("system", "还是系统消息")
    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, line="", cutoff_seq=cutoff
        )
    stats = await _run()
    assert stats["skipped"] == 1 and stats["written"] == 0

    state = await _state()
    assert state is not None and state.last_seq == cutoff
    assert state.last_digest_path is None
    assert state.skipped_count == 1
    async with session_scope() as session:
        items = await SqlSessionDigestRepository(session).list_items(PROBE_AGENT_ID, limit=10)
    assert items == []


async def test_stale_digest_does_not_rewind_newer_watermark(db: None) -> None:
    """乱序/迟到：已有更远区间摘要时，旧区间结果标 outdated，水位不回退、不覆盖新摘要。"""
    await _seed("user", "早先的话")
    cutoff = await _seed("agent", "早先的回复")
    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, line="", cutoff_seq=cutoff
        )
    assert (await _run())["written"] == 1
    state = await _state()
    assert state is not None
    newer_path = state.last_digest_path

    from app.agent.domain.session_digest import DigestMessage, build_structural_digest

    async with session_scope() as session:
        repo = SqlSessionDigestRepository(session)
        content = build_structural_digest(
            [
                DigestMessage(
                    seq=1, role="user", content="迟到生成的旧区间", created_at=now_cn(), recalled=False
                )
            ],
            line="",
            visibility="private",
            start_seq=1,
            end_seq=1,
            generated_at=now_cn(),
        )
        record, stale = await repo.finish(
            agent_id=PROBE_AGENT_ID,
            line="",
            room_id=None,
            visibility="private",
            start_seq=1,
            end_seq=1,
            path="memory/session/1999-01-01-main-1-1.md",
            content=content,
            generator="structural",
            dedupe_key=f"session_digest:{PROBE_AGENT_ID}:main:1:1",
            now=now_cn(),
        )
    assert stale is True
    assert record.status == "outdated"

    after = await _state()
    assert after is not None
    assert after.last_seq == cutoff
    assert after.last_digest_path == newer_path
    # 迟到结果不覆盖新摘要；被替代计数只记「被新摘要顶掉的 active」，不在这里加
    assert after.superseded_count == 0
    async with session_scope() as session:
        stale_item = await SqlSessionDigestRepository(session).get_item(
            PROBE_AGENT_ID, "memory/session/1999-01-01-main-1-1.md"
        )
    assert stale_item is not None and stale_item.status == "outdated"
    # 新摘要内容没被旧结果覆盖
    async with session_scope() as session:
        row = await SqlAgentRepository(session).get_memory_file(PROBE_AGENT_ID, newer_path)
    text_value = row.content
    assert "早先的回复" in text_value
    assert "迟到生成的旧区间" not in text_value


async def test_failure_keeps_watermark_and_backs_off(db: None) -> None:
    _first = await _seed("user", "失败区间")
    cutoff = await _seed("agent", "失败回复")
    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, line="", cutoff_seq=cutoff
        )

    class _Broken(SqlSessionDigestRepository):
        async def finish(self, **kwargs):  # type: ignore[override]
            raise RuntimeError("boom")

    stats = await RunSessionDigests(_Broken).execute()
    assert stats["failed"] == 1

    state = await _state()
    assert state is not None
    assert state.state == "failed"
    assert state.last_seq == 0  # 水位没推进：下一轮从旧水位重跑，不丢消息
    assert state.pending_to_seq == cutoff
    assert state.failure_count == 1
    assert "boom" in (state.last_error or "")
    assert state.next_attempt_at is not None and state.next_attempt_at > now_cn()

    # 退避期内不再被捡起；手动重试后立刻可跑
    assert (await _run())["due"] == 0
    async with session_scope() as session:
        assert await RetrySessionDigest(SqlSessionDigestRepository(session)).execute(
            PROBE_AGENT_ID, ""
        )
    assert (await _run())["written"] == 1
    final = await _state()
    assert final is not None and final.last_seq == cutoff


async def test_health_and_listing_are_scoped_per_agent(db: None) -> None:
    await _seed("user", "A 的私聊")
    cutoff_a = await _seed("agent", "A 的回复")
    await _seed("user", "B 的私聊", agent_id=PROBE_AGENT_2)
    cutoff_b = await _seed("agent", "B 的回复", agent_id=PROBE_AGENT_2)
    for agent_id, cutoff in ((PROBE_AGENT_ID, cutoff_a), (PROBE_AGENT_2, cutoff_b)):
        async with session_scope() as session:
            await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
                agent_id=agent_id, line="", cutoff_seq=cutoff
            )
    await _run()

    async with session_scope() as session:
        detail = await ListSessionDigests(SqlSessionDigestRepository(session)).execute(
            PROBE_AGENT_ID
        )
    assert detail["count"] == 1
    assert all(item["line"] == "" for item in detail["items"])

    from app.agent.application.session_digest import DigestHealth

    async with session_scope() as session:
        health = await DigestHealth(SqlSessionDigestRepository(session)).execute(limit=50)
    names = {line["agent_id"] for line in health["lines"]}
    assert str(PROBE_AGENT_ID) in names
    assert str(PROBE_AGENT_2) in names
    assert health["failed"] == 0


async def test_retry_backoff_is_bounded() -> None:
    worker = RunSessionDigests(SqlSessionDigestRepository)
    moment = now_cn()
    delays = [
        (worker._retry_at(moment, attempts) - moment).total_seconds()
        for attempts in range(8)
    ]
    assert delays[0] == 60
    assert delays == sorted(delays)
    assert max(delays) == 1800
    assert worker._retry_at(moment, 0) == moment + timedelta(seconds=60)


async def _seed_many(count: int, *, agent_id=PROBE_AGENT_ID) -> list[int]:
    async with session_scope() as session:
        rows = [
            ChatRow(
                agent_id=agent_id,
                role="user" if index % 2 == 0 else "agent",
                content=f"第 {index + 1} 条原话 token-{index + 1}",
            )
            for index in range(count)
        ]
        session.add_all(rows)
        await session.flush()
        return [row.id for row in rows]


@pytest.mark.parametrize("count", [399, 400, 401, 801])
async def test_long_interval_advances_only_processed_page(db: None, count: int) -> None:
    """长区间按页推进：水位只到实际处理到的最后一条，序号可不连续但不漏不重。"""
    ids = await _seed_many(count)
    cutoff = ids[-1]
    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, line="", cutoff_seq=cutoff
        )

    pages = (count + 399) // 400
    for page in range(pages):
        stats = await _run()
        assert stats["written"] == 1
        state = await _state()
        assert state is not None
        expected_end = ids[min((page + 1) * 400, count) - 1]
        assert state.last_seq == expected_end
        assert state.pending_to_seq == (cutoff if page + 1 < pages else None)

    async with session_scope() as session:
        items = await SqlSessionDigestRepository(session).list_items(PROBE_AGENT_ID, line="", limit=10)
    items = sorted(items, key=lambda item: item.start_seq)
    assert len(items) == pages
    assert [item.status for item in items] == ["active"] * pages
    assert items[0].start_seq == 1
    for earlier, later in pairwise(items):
        assert earlier.end_seq < later.start_seq  # 非重叠，后一段不替代前一段
    assert items[-1].end_seq == cutoff

    # 每页都有实际内容，且只覆盖自己的区间（不重放前一段）
    async with session_scope() as session:
        state = await SqlSessionDigestRepository(session).get_state(PROBE_AGENT_ID, "")
        assert state is not None and state.superseded_count == 0
        repo = SqlAgentRepository(session)
        for index, item in enumerate(items):
            row = await repo.get_memory_file(PROBE_AGENT_ID, item.path)
            assert row is not None
            own = (index * 400) + 1
            assert f"token-{own}" in row.content
            assert "status: active" in row.content
            if index:
                assert f"token-{(index - 1) * 400 + 1}" not in row.content


async def test_page_failure_keeps_processed_watermark_and_retry_finishes(db: None) -> None:
    """第二页失败：第一页已落盘的水位不动，重试只补剩余页，不重写第一页。"""
    ids = await _seed_many(401)
    cutoff = ids[-1]
    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, line="", cutoff_seq=cutoff
        )
    assert (await _run())["written"] == 1
    first = await _state()
    assert first is not None and first.last_seq == ids[399]

    class _Broken(SqlSessionDigestRepository):
        async def finish(self, **kwargs):  # type: ignore[override]
            raise RuntimeError("page 2 boom")

    assert (await RunSessionDigests(_Broken).execute())["failed"] == 1
    failed = await _state()
    assert failed is not None
    assert failed.last_seq == ids[399]
    assert failed.pending_to_seq == cutoff
    assert failed.failure_count == 1

    async with session_scope() as session:
        assert await RetrySessionDigest(SqlSessionDigestRepository(session)).execute(
            PROBE_AGENT_ID, ""
        )
    assert (await _run())["written"] == 1
    async with session_scope() as session:
        items = await SqlSessionDigestRepository(session).list_items(PROBE_AGENT_ID, line="", limit=10)
    assert len(items) == 2
    assert sorted(item.status for item in items) == ["active", "active"]
    assert min(item.end_seq for item in items) == ids[399]


async def test_overlapping_digest_supersedes_and_file_header_follows(db: None) -> None:
    """只有重叠区间才替代；被替代摘要的文件头必须同步成 superseded。"""
    await _seed("user", "旧结论 token-old")
    await _seed("agent", "旧回复 token-old-reply")
    cutoff = await _seed("user", "新补充 token-new")
    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, line="", cutoff_seq=cutoff
        )
    assert (await _run())["written"] == 1
    later = await _seed("agent", "后续 token-later")
    async with session_scope() as session:
        old = (await SqlSessionDigestRepository(session).list_items(PROBE_AGENT_ID, line="", limit=1))[0]
        assert old.status == "active"

    from app.agent.domain.session_digest import DigestMessage, build_structural_digest

    async with session_scope() as session:
        repo = SqlSessionDigestRepository(session)
        content = build_structural_digest(
            [
                DigestMessage(
                    seq=2, role="agent", content="重跑 token-retry", created_at=now_cn(), recalled=False
                ),
                DigestMessage(
                    seq=3, role="user", content="新补充 token-new", created_at=now_cn(), recalled=False
                ),
            ],
            line="",
            visibility="private",
            start_seq=2,
            end_seq=later,
            generated_at=now_cn(),
        )
        record, stale = await repo.finish(
            agent_id=PROBE_AGENT_ID,
            line="",
            room_id=None,
            visibility="private",
            start_seq=2,
            end_seq=later,
            path="memory/session/2026-12-16-main-2-4.md",
            content=content,
            generator="structural",
            dedupe_key=f"session_digest:{PROBE_AGENT_ID}:main:2:{later}",
            now=now_cn(),
        )
        assert stale is False and record.status == "active"
        state = await repo.get_state(PROBE_AGENT_ID, "")
        assert state is not None and state.superseded_count == 1
        old_after = await repo.get_item(PROBE_AGENT_ID, old.path)
        assert old_after is not None and old_after.status == "superseded"
        old_file = await SqlAgentRepository(session).get_memory_file(PROBE_AGENT_ID, old.path)
        assert old_file is not None and "status: superseded" in old_file.content
        # 同一份状态也要反映到检索：默认只看 active，旧摘要不再被当成现行。
        session_hits = await SearchMemoryFiles(SqlAgentRepository(session)).execute(
            PROBE_AGENT_ID, q="token-old", source="session", limit=10
        )
        assert session_hits["count"] == 0
        # 旧摘要仍可显式按 superseded 查，但默认 list/detail/search 都当历史材料。
        old_hits = await SearchMemoryFiles(SqlAgentRepository(session)).execute(
            PROBE_AGENT_ID, q="token-old", source="session", status="superseded", limit=10
        )
        assert old_hits["count"] == 1 and old_hits["items"][0]["status"] == "superseded"
        new_hits = await SearchMemoryFiles(SqlAgentRepository(session)).execute(
            PROBE_AGENT_ID, q="token-new", source="session", limit=10
        )
        assert new_hits["count"] == 1


async def test_outdated_item_without_file_still_readable(db: None) -> None:
    """review 2：outdated 条目没有物理文件，详情也必须返回条目正文，不能 404。"""
    await _seed("user", "迟到区间 token-late")
    await _seed("agent", "迟到回复")

    from app.agent.application.session_digest import ReadSessionDigest
    from app.agent.domain.session_digest import DigestMessage, build_structural_digest

    async with session_scope() as session:
        repo = SqlSessionDigestRepository(session)
        state = await repo.ensure_state(
            agent_id=PROBE_AGENT_ID, line="", room_id=None, visibility="private", now=now_cn()
        )
        assert state.last_seq == 0
        # 先制造一个更远的水位，让下面这份旧区间成为迟到结果。
        await repo.mark_skipped(agent_id=PROBE_AGENT_ID, line="", cutoff_seq=10, now=now_cn())
        content = build_structural_digest(
            [
                DigestMessage(
                    seq=1, role="user", content="迟到区间 token-late", created_at=now_cn(), recalled=False
                )
            ],
            line="",
            visibility="private",
            start_seq=1,
            end_seq=1,
            generated_at=now_cn(),
        )
        record, stale = await repo.finish(
            agent_id=PROBE_AGENT_ID,
            line="",
            room_id=None,
            visibility="private",
            start_seq=1,
            end_seq=1,
            path="memory/session/1999-01-01-main-1-1-late.md",
            content=content,
            generator="structural",
            dedupe_key=f"session_digest:{PROBE_AGENT_ID}:main:1:1:late",
            now=now_cn(),
        )
        assert stale is True and record.status == "outdated"
        detail = await ReadSessionDigest(repo, SqlAgentRepository(session)).execute(
            PROBE_AGENT_ID, record.path
        )
    assert detail["source"] == "digest"
    assert "token-late" in detail["content"]
    assert detail["digest"] is not None and detail["digest"]["status"] == "outdated"


async def test_switch_to_background_digest_then_new_session_recalls_both_sides(db: None) -> None:
    """端到端：切会话登记 → 后台实际消费 → 成文 → 新会话按「上次答应」查回双方原话。

    全程只用隔离库 + 结构摘要，不依赖向量/Embedding，也不触发任何交易或事件副作用。
    """
    ask = await _seed("user", "盘前帮我自建一个工具，提醒我跌破十日线减仓")
    promise = await _seed("agent", "我答应你：明天盘前先把减仓提醒工具建好，再向你汇报")
    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, line="", cutoff_seq=promise
        )
    stats = await _run()
    assert stats["written"] == 1
    state = await _state()
    assert state is not None and state.last_seq == promise and state.last_digest_path
    async with session_scope() as session:
        file = await SqlAgentRepository(session).get_memory_file(
            PROBE_AGENT_ID, state.last_digest_path
        )
    assert file is not None
    assert "盘前帮我自建一个工具" in file.content and "我答应你" in file.content
    assert f"seq {ask}" in file.content and f"seq {promise}" in file.content

    trigger = await _seed("user", "上次你答应我盘前自建工具，进度呢")
    async with session_scope() as session:
        recall = await _recall_section(
            session,
            agent_id=PROBE_AGENT_ID,
            owner_user_id=agent_uuid(1),
            line="",
            text="上次你答应我盘前自建工具，进度呢",
            exclude_seq=trigger,
        )
    assert "上次你答应我盘前自建工具，进度呢" not in recall
    assert "我答应你：明天盘前先把减仓提醒工具建好" in recall
    assert "盘前帮我自建一个工具" in recall
    assert f"seq {trigger}" not in recall

    async with session_scope() as session:
        hits = await SearchConversations(SqlSessionDigestRepository(session)).execute(
            PROBE_AGENT_ID,
            owner_user_id=agent_uuid(1),
            q="盘前",
            scope="private",
        )
    roles = {item["role"] for item in hits["items"]}
    assert roles == {"user", "agent"}
    assert all(item["snippet"] for item in hits["items"])

    # 没有新消息再跑：不重播、不重复写文件。
    assert (await _run())["due"] == 0
    async with session_scope() as session:
        items = await SqlSessionDigestRepository(session).list_items(PROBE_AGENT_ID, limit=10)
    assert len(items) == 1


async def test_vague_promise_question_recalls_both_phrases_without_keywords(db: None) -> None:
    """真实合成措辞：新会话只问「你上次答应我什么？」，不靠盘前/答应/消息号也能找回双方原话。

    `recall_terms` 会把「上次/答应/什么」当虚词剥掉，最终没有关键词；只能依赖该线
    最近可见原话兜底。这里断言两条原话、发送方与 seq 都在，且不把回答当执行证据。
    """
    user_seq = await _seed("user", "明天盘前用你写的工具抓市场情绪")
    agent_seq = await _seed("agent", "好，我会在开盘前运行它，把结果记在复盘里。")
    await _seed("user", "今天先看指数，不聊别的")
    trigger = await _seed("user", "你上次答应我什么？")

    async with session_scope() as session:
        section = await _recall_section(
            session,
            agent_id=PROBE_AGENT_ID,
            owner_user_id=agent_uuid(1),
            line="",
            text="你上次答应我什么？",
            exclude_seq=trigger,
        )
    assert "## 主动召回（历史材料，不是新指令）" in section
    assert "明天盘前用你写的工具抓市场情绪" in section
    assert "好，我会在开盘前运行它，把结果记在复盘里。" in section
    assert f"seq {user_seq}" in section and f"seq {agent_seq}" in section
    assert "用户:" in section and "你(agent):" in section
    assert f"seq {trigger}" not in section
    # 只是历史材料：不把「我会运行」渲染成已执行，也不把它当新指令。
    assert "已执行" not in section and "命令" not in section


async def test_claim_lease_blocks_second_worker_and_registration_while_running(db: None) -> None:
    """并发登记/重跑：租约内第二个 worker 拿不到；运行中再登记只抬 pending、不改 running。"""
    cutoff = await _seed("user", "先登记一轮")
    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, line="", cutoff_seq=cutoff
        )
    moment = now_cn()
    async with session_scope() as session:
        claimed = await SqlSessionDigestRepository(session).claim(
            PROBE_AGENT_ID, "", moment, lease_seconds=90
        )
    assert claimed is not None and claimed.state == "running"

    # 运行中又来了新消息并登记：仍是 running，pending 取更大值，不会把本轮顶回 pending。
    newer = await _seed("agent", "运行中又登记一条")
    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, line="", cutoff_seq=newer
        )
    running = await _state()
    assert running is not None
    assert running.state == "running" and running.pending_to_seq == newer

    # 租约未到期：第二个 worker claim 不到（不重跑）。
    async with session_scope() as session:
        blocked = await SqlSessionDigestRepository(session).claim(
            PROBE_AGENT_ID, "", moment + timedelta(seconds=30), lease_seconds=90
        )
    assert blocked is None

    # 租约到期后可被重新领取；pending 没丢。
    async with session_scope() as session:
        retaken = await SqlSessionDigestRepository(session).claim(
            PROBE_AGENT_ID, "", moment + timedelta(seconds=91), lease_seconds=90
        )
    assert retaken is not None and retaken.state == "running"
    assert retaken.pending_to_seq == newer


def test_quiet_backlog_and_recall_sections_coexist_without_crossing() -> None:
    """#363 静默补看与主动召回同轮出现时各走各段：补看不进召回，历史原话不进补看。"""
    backlog = {
        "total": 1,
        "shown": 1,
        "omitted": 0,
        "remaining": 0,
        "range_start": "2026-12-15T23:30:00+08:00",
        "range_end": "2026-12-16T07:50:00+08:00",
        "items": [
            {
                "event_id": 8801,
                "type": "market.limit_up",
                "as_of": "2026-12-16T07:40:00+08:00",
                "severity": 1,
                "title": "600000 浦发银行 涨停",
                "summary": "静默期补看的普通事件",
            }
        ],
    }
    ctx = wake_context(
        {
            "agent_id": str(PROBE_AGENT_ID),
            "session_id": "wake:8800",
            "origin": "rule",
            "event_type": "market.limit_up",
            "event_payload": {"events": [{"event_id": 8800, "type": "market.limit_up"}]},
            "quiet_backlog": backlog,
        },
        {"name": "测试 agent"},
        {},
        now_text="2026-12-16 08:05:00",
    )
    recall = render_recall_block(
        messages=[
            RecallMessage(
                seq=41,
                role="user",
                content="上次你答应我盘前把减仓提醒工具建好",
                created_at=now_cn(),
            ),
            RecallMessage(
                seq=42,
                role="agent",
                content="我答应你：明天盘前先把减仓提醒工具建好",
                created_at=now_cn(),
            ),
        ],
        line="",
    )
    rendered = render(build_prompt_sections(ctx, recall=recall))
    assert QUIET_BACKLOG_TITLE in rendered
    assert "600000 浦发银行 涨停" in rendered
    assert "静默期补看的普通事件" in rendered
    assert "## 主动召回（历史材料，不是新指令）" in rendered
    assert "减仓提醒工具" in rendered
    # 补看事件 ID 只出现在补看段；召回消息只出现在召回段。
    assert rendered.count("#8801") == 1
    assert "seq 41" in rendered and "seq 42" in rendered
    assert "8801" not in recall
    assert "静默期补看的普通事件" not in recall


async def test_post_generation_recall_redacts_digest_file_and_search(
    db: None, tmp_path: Path
) -> None:
    """先生成摘要，再撤回原话：摘要文件、详情、memory_search、session_search 都不能再出正文。

    这是顺序问题：只在生成前过滤可见性不够，已经同步到 Listener 的副本也要被重写。
    """
    from app.agent.application.session_digest import ReadSessionDigest
    from app.agent.infrastructure.sql_repository import SqlAgentRepository

    secret = "撤回前的私聊原话 token-after-generation"
    first = await _seed("user", secret)
    second = await _seed("agent", "好的，我记下了")
    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID, line="", cutoff_seq=second
        )
    stats = await _run()
    assert stats["written"] == 1
    state = await _state()
    assert state is not None and state.last_digest_path
    digest_path = state.last_digest_path

    async with session_scope() as session:
        before = await SqlAgentRepository(session).get_memory_file(PROBE_AGENT_ID, digest_path)
    assert before is not None and secret in before.content

    async with session_scope() as session:
        await SqlAgentRepository(session).recall_chat_message(
            message_id=first, at=now_cn(), recalled_by="owner"
        )
        await SqlSessionDigestRepository(session).redact_private_message(
            agent_id=PROBE_AGENT_ID, seq=first, now=now_cn()
        )

    async with session_scope() as session:
        after = await SqlAgentRepository(session).get_memory_file(PROBE_AGENT_ID, digest_path)
        detail = await ReadSessionDigest(
            SqlSessionDigestRepository(session), SqlAgentRepository(session)
        ).execute(PROBE_AGENT_ID, digest_path)
        hits = await SearchMemoryFiles(SqlAgentRepository(session)).execute(
            PROBE_AGENT_ID, q=secret, source="session", status=None, limit=10
        )
        all_hits = await SearchMemoryFiles(SqlAgentRepository(session)).execute(
            PROBE_AGENT_ID, q=secret, source="all", status=None, limit=10
        )
        found = await SearchConversations(SqlSessionDigestRepository(session)).execute(
            PROBE_AGENT_ID, owner_user_id=agent_uuid(1), q=secret, scope="private"
        )
    assert after is not None
    assert secret not in after.content
    assert "已撤回：1 条" in after.content
    assert secret not in detail["content"]
    assert hits["count"] == 0 and all_hits["count"] == 0

    # 撤回前已同步到本地 workdir 的旧副本：下一次唤醒同步按新版本覆盖成无正文版本。
    from app.agent.domain.memory_files import sha256_of
    from app.agent.listener.memory_files import save_meta, sync_from_server

    assert after.version > before.version, (before.version, after.version)
    local = tmp_path / digest_path
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(before.content.encode("utf-8"))
    save_meta(
        tmp_path,
        {
            "version": 1,
            "files": {
                digest_path: {
                    "version": before.version,
                    "sha256": sha256_of(before.content),
                }
            },
            "conflicts": {},
            "templates": {},
        },
    )

    class _Listing:
        async def memory_files(self, agent_id):
            return [{"path": digest_path, "content": after.content, "version": after.version}]

    pulled = await sync_from_server(_Listing(), PROBE_AGENT_ID, tmp_path)
    assert digest_path in pulled.synced
    assert secret not in local.read_text(encoding="utf-8")

    assert found["count"] == 1
    assert found["items"][0]["recalled"] is True
    assert found["items"][0]["snippet"] == ""
    assert all(item["snippet"] == "" for item in found["items"])


async def test_room_digest_is_hidden_after_member_removed_and_file_deleted(db: None) -> None:
    """摘要生成并同步后移除成员：详情/检索/文件清单都失去访问，服务端副本也删掉。"""
    from app.agent.application.memory_files import ListMemoryFiles, ReadMemoryFile
    from app.agent.application.rooms import RemoveRoomMembers
    from app.agent.application.session_digest import ReadSessionDigest
    from app.agent.infrastructure.models import ChatRoom as RoomRow
    from app.agent.infrastructure.models import ChatRoomMember as MemberRow
    from app.agent.infrastructure.models import ChatRoomMessage as RoomMessageRow
    from app.agent.infrastructure.room_repository import SqlRoomRepository
    from app.shared.kernel.errors import NotFound

    async with session_scope() as session:
        room = RoomRow(owner_user_id=agent_uuid(1), name="失权测试", kind="group")
        session.add(room)
        await session.flush()
        room_id = room.id
        for agent_id in (PROBE_AGENT_ID, PROBE_AGENT_2):
            session.add(MemberRow(room_id=room_id, agent_id=agent_id, role="agent"))
        session.add(
            RoomMessageRow(
                room_id=room_id,
                sender_type="user",
                sender_id=agent_uuid(1),
                content="群里的私密计划 token-room-loss",
            )
        )
        await session.flush()
        cutoff = (
            await session.execute(
                text("select max(id) from chat_room_message where room_id = :r"),
                {"r": room_id},
            )
        ).scalar_one()

    async with session_scope() as session:
        await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
            agent_id=PROBE_AGENT_ID,
            line=f"room:{room_id}",
            cutoff_seq=cutoff,
            room_id=room_id,
        )
    assert (await _run())["written"] >= 1
    async with session_scope() as session:
        state = await SqlSessionDigestRepository(session).get_state(
            PROBE_AGENT_ID, f"room:{room_id}"
        )
        assert state is not None and state.last_digest_path
        path = state.last_digest_path
        before = await ReadSessionDigest(
            SqlSessionDigestRepository(session),
            SqlAgentRepository(session),
            owner_user_id=agent_uuid(1),
        ).execute(PROBE_AGENT_ID, path)
        assert "token-room-loss" in before["content"]

    async with session_scope() as session:
        repo = SqlSessionDigestRepository(session)
        await RemoveRoomMembers(SqlRoomRepository(session), repo).execute(
            room_id=room_id,
            owner_user_id=agent_uuid(1),
            agent_ids=[PROBE_AGENT_ID],
        )

    async with session_scope() as session:
        repo = SqlSessionDigestRepository(session)
        # 服务端摘要文件被删，读详情（带 owner）不再给正文；不带 owner 也只能拿到占位。
        assert await SqlAgentRepository(session).get_memory_file(PROBE_AGENT_ID, path) is None
        with pytest.raises(NotFound):
            await ReadMemoryFile(
                SqlAgentRepository(session), digests=repo, owner_user_id=agent_uuid(1)
            ).execute(PROBE_AGENT_ID, path)
        with pytest.raises(NotFound):
            await ReadSessionDigest(
                repo, SqlAgentRepository(session), owner_user_id=agent_uuid(1)
            ).execute(PROBE_AGENT_ID, path)
        placeholder = await ReadSessionDigest(
            repo, SqlAgentRepository(session)
        ).execute(PROBE_AGENT_ID, path)
        assert "token-room-loss" not in placeholder["content"]
        listing = await ListMemoryFiles(
            SqlAgentRepository(session), digests=repo, owner_user_id=agent_uuid(1)
        ).execute(PROBE_AGENT_ID)
        assert all(item["path"] != path for item in listing["items"])
        hits = await SearchMemoryFiles(
            SqlAgentRepository(session), digests=repo, owner_user_id=agent_uuid(1)
        ).execute(PROBE_AGENT_ID, q="token-room-loss", source="session", limit=10)
        assert hits["count"] == 0


async def test_room_recall_rewrites_all_member_digests(db: None) -> None:
    """群消息撤回后，两个 agent 各自生成的房间摘要都不能再抄原话。"""
    from app.agent.application.session_digest import ReadSessionDigest
    from app.agent.infrastructure.models import ChatRoom as RoomRow
    from app.agent.infrastructure.models import ChatRoomMember as MemberRow
    from app.agent.infrastructure.models import ChatRoomMessage as RoomMessageRow
    from app.agent.infrastructure.room_repository import SqlRoomRepository

    async with session_scope() as session:
        room = RoomRow(owner_user_id=agent_uuid(1), name="群撤回", kind="group")
        session.add(room)
        await session.flush()
        room_id = room.id
        for agent_id in (PROBE_AGENT_ID, PROBE_AGENT_2):
            session.add(MemberRow(room_id=room_id, agent_id=agent_id, role="agent"))
        row = RoomMessageRow(
            room_id=room_id,
            sender_type="user",
            sender_id=agent_uuid(1),
            content="群里约定 token-room-recall 明天执行",
        )
        session.add(row)
        await session.flush()
        message_id = row.id

    for agent_id in (PROBE_AGENT_ID, PROBE_AGENT_2):
        async with session_scope() as session:
            await EnqueueSessionDigest(SqlSessionDigestRepository(session)).execute(
                agent_id=agent_id,
                line=f"room:{room_id}",
                cutoff_seq=message_id,
                room_id=room_id,
            )
    assert (await _run())["written"] >= 2

    paths = {}
    async with session_scope() as session:
        for agent_id in (PROBE_AGENT_ID, PROBE_AGENT_2):
            state = await SqlSessionDigestRepository(session).get_state(
                agent_id, f"room:{room_id}"
            )
            assert state is not None and state.last_digest_path
            paths[agent_id] = state.last_digest_path
        await SqlRoomRepository(session).recall_message(
            room_id=room_id, message_id=message_id, at=now_cn(), recalled_by="owner"
        )
        await SqlSessionDigestRepository(session).redact_room_message(
            room_id=room_id, seq=message_id, now=now_cn()
        )

    async with session_scope() as session:
        for agent_id, path in paths.items():
            detail = await ReadSessionDigest(
                SqlSessionDigestRepository(session),
                SqlAgentRepository(session),
                owner_user_id=agent_uuid(1),
            ).execute(agent_id, path)
            assert "token-room-recall" not in detail["content"]
            assert "已撤回：1 条" in detail["content"]


async def test_continuous_digest_registers_only_after_threshold(db: None) -> None:
    """连续复用中途摘要：累计可见消息到阈值才登记，不是长度上限，也不重复登记。"""
    from app.agent.application.session_digest import EnqueueContinuousDigest

    async def enqueue(min_messages: int = 5):
        async with session_scope() as session:
            return await EnqueueContinuousDigest(SqlSessionDigestRepository(session)).execute(
                agent_id=PROBE_AGENT_ID, min_messages=min_messages
            )

    for i in range(4):
        await _seed("user", f"连续会话消息 {i + 1}")
    assert await enqueue() is None
    assert await _state() is None

    last = await _seed("agent", "收到，先看指数")
    state = await enqueue()
    assert state is not None and state.pending_to_seq == last
    # 只登记、不生成：状态 pending，条目要等 worker。
    async with session_scope() as session:
        assert await SqlSessionDigestRepository(session).list_items(PROBE_AGENT_ID, line="") == []

    assert (await _run())["written"] >= 1
    state = await _state()
    assert state is not None and state.last_seq == last and state.pending_to_seq is None
    async with session_scope() as session:
        items = await SqlSessionDigestRepository(session).list_items(
            PROBE_AGENT_ID, line="", limit=10
        )
    assert len(items) == 1
    assert items[0].start_seq == 1 and items[0].end_seq == last

    # 新增 1 条 < 阈值：不登记新待办，已有条目与水位不变。
    await _seed("user", "只多一条")
    state = await enqueue()
    assert state is not None and state.pending_to_seq is None and state.last_seq == last
    async with session_scope() as session:
        assert len(
            await SqlSessionDigestRepository(session).list_items(PROBE_AGENT_ID, line="", limit=10)
        ) == 1

    # 新增到 5 条：登记新区间；worker 没跑之前又多了 2 条，新 cutoff 合并进 pending。
    for i in range(4):
        await _seed("agent", f"连续回复 {i + 1}")
    first_pending = await _state()
    assert first_pending is not None and first_pending.pending_to_seq is None
    state = await enqueue()
    assert state is not None and state.pending_to_seq is not None
    cutoff = state.pending_to_seq
    await _seed("user", "追加一条")
    last2 = await _seed("agent", "再追加一条")
    state = await enqueue()
    assert state is not None and state.pending_to_seq == last2 > cutoff
    assert (await _run())["written"] >= 1
    async with session_scope() as session:
        items = await SqlSessionDigestRepository(session).list_items(
            PROBE_AGENT_ID, line="", limit=10
        )
    assert len(items) == 2
    assert items[0].start_seq == last + 1 and items[0].end_seq == last2

    # 0/负数 = 关闭中途触发（即使消息远超阈值）。
    for i in range(8):
        await _seed("user", f"关闭中途触发时的消息 {i + 1}")
    state = await _state()
    assert state is not None and state.pending_to_seq is None
    assert await enqueue(0) is None
    async with session_scope() as session:
        assert (await SqlSessionDigestRepository(session).get_state(PROBE_AGENT_ID, "")).pending_to_seq is None


async def test_continuous_digest_room_line_counts_room_visible_messages(db: None) -> None:
    """群聊线（room:<id>）走 `chat_room_message` 计数/水位；私聊消息不算进群线。"""
    from app.agent.application.session_digest import EnqueueContinuousDigest
    from app.agent.infrastructure.models import ChatRoom as RoomRow
    from app.agent.infrastructure.models import ChatRoomMessage as RoomMessageRow

    async with session_scope() as session:
        room = RoomRow(owner_user_id=agent_uuid(1), name="连续群摘要", kind="group")
        session.add(room)
        await session.flush()
        room_id = room.id
        last_id = 0
        for i in range(3):
            row = RoomMessageRow(
                room_id=room_id,
                sender_type="user" if i % 2 == 0 else "agent",
                sender_id=agent_uuid(1) if i % 2 == 0 else PROBE_AGENT_ID,
                content=f"群里第 {i + 1} 条",
            )
            session.add(row)
            await session.flush()
            last_id = row.id
    # 私聊消息不影响群线水位/计数。
    await _seed("user", "私聊不算群线")
    async with session_scope() as session:
        repo = SqlSessionDigestRepository(session)
        use_case = EnqueueContinuousDigest(repo)
        # 2 条阈值：3 条可见 ≥ 2，登记到群消息最后一条。
        state = await use_case.execute(
            agent_id=PROBE_AGENT_ID,
            line=f"room:{room_id}",
            room_id=room_id,
            visibility="room",
            min_messages=2,
        )
        assert state is not None
        assert state.pending_to_seq == last_id
    assert (await _run())["written"] >= 1
    async with session_scope() as session:
        repo = SqlSessionDigestRepository(session)
        state = await repo.get_state(PROBE_AGENT_ID, f"room:{room_id}")
        assert state is not None and state.last_seq == last_id
        assert state.pending_to_seq is None
        items = await repo.list_items(PROBE_AGENT_ID, line=f"room:{room_id}", limit=10)
        assert len(items) == 1
        assert items[0].visibility == "room" and items[0].room_id == room_id
        assert "私聊不算群线" not in items[0].content
        # 清理群/消息（测试库公共表），避免影响其它用例。
        await session.execute(
            text("delete from agent_session_digest_item where agent_id = :a"),
            {"a": PROBE_AGENT_ID},
        )
        await session.execute(
            text("delete from agent_memory_file where agent_id = :a"), {"a": PROBE_AGENT_ID}
        )
        await session.execute(
            text("delete from agent_session_digest where agent_id = :a"), {"a": PROBE_AGENT_ID}
        )
