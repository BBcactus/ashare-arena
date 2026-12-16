"""会话摘要真库契约：登记 → worker 消费 → 只写新增区间 → 幂等/乱序/失败退避。

为什么要真库：水位是 `UPDATE ... RETURNING` + `FOR UPDATE SKIP LOCKED`，幂等靠唯一索引，
假仓储只能验证「调没调」，验证不了并发下的区间推进与去重。库连不上整文件 skip。
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.agent.application.memory_search import SearchMemoryFiles
from app.agent.application.session_digest import (
    EnqueueSessionDigest,
    ListSessionDigests,
    RetrySessionDigest,
    RunSessionDigests,
)
from app.agent.infrastructure.models import ChatMessage as ChatRow
from app.agent.infrastructure.session_digest_repository import SqlSessionDigestRepository
from app.agent.infrastructure.sql_repository import SqlAgentRepository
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
    assert "[已撤回]" in content
    # 区间口径是开区间 (last_seq, cutoff]：首次摘要从 seq 1 起，不按首条消息号裁
    assert f"range: 1-{last}" in content
    assert f"seq {first}" in content
    assert len(content.encode("utf-8")) <= 2048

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
    assert statuses[1] == "superseded"
    assert statuses[cutoff1 + 1] == "active"
    async with session_scope() as session:
        state = await SqlSessionDigestRepository(session).get_state(PROBE_AGENT_ID, "")
    assert state is not None and state.superseded_count == 1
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
