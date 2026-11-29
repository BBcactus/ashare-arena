"""上下文清理的真库契约（item 243 S5）：正文真的空了、sections 真的没了区间、
tool_result 真的截到 8KB 且元数据没丢、重跑真的 0 行。

为什么要真库：`content=''` / `jsonb` 合并 / `octet_length` 截断都是 SQL 语义，
假仓储只能验证 Python 分支。**用 `agent_ids` 限定探针 agent + 把 `now` 钉在很早的
时间点**，清理范围只覆盖本用例造的行，绝不让共享开发库里的真数据超期命中。
库连不上整个文件 skip（同 `test_agent_context_read_db.py`）。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select, text

from app.agent.application.context_cleanup import PurgeAgentContext
from app.agent.infrastructure.context_cleanup_repository import (
    SqlContextCleanupRepository,
)
from app.agent.infrastructure.models import (
    AgentConversation,
    AgentConversationEvent,
    RunPrompt,
)
from app.shared.infra.db import session_scope
from tests.identity_fixtures import agent_uuid

LOOP_SCOPE = "session"
#: 探针 agent：99 段避开真 agent（同 `test_agent_context_read_db` 的约定）。
PROBE_AGENT_ID = agent_uuid(993711)
NOW = datetime(2026, 11, 26, 4, 10, tzinfo=UTC)
OLD = NOW - timedelta(days=40)  # 超期（保留 30 天）
FRESH = NOW - timedelta(days=1)  # 未超期
BIG_TEXT = "中" * 3000  # 9000 字节，超过 8192


def _sid() -> str:
    return f"sess-cleanup-{uuid.uuid4()}"


def _run_prompt_row(*, session_id: str, at: datetime, content: str) -> RunPrompt:
    sections = [
        {"key": "who", "title": "你是谁", "source": "static", "start": 0, "end": 2},
        {"key": "situation", "title": "盘面", "source": "market", "start": 2, "end": 4},
    ]
    return RunPrompt(
        agent_id=PROBE_AGENT_ID,
        run_id=8001,
        session_id=session_id,
        batch_id=f"turn-{session_id}",
        variant="full",
        attempt=0,
        used=True,
        fallback=False,
        rotated=False,
        transport="acp",
        cli="claude",
        origin="scheduler",
        access="held",
        content=content,
        content_chars=len(content),
        content_sha256="z" * 64,
        truncated=False,
        sections=sections,
        session_info={"total_tokens": 123, "verdict": "首轮全量", "load_failed": False},
        reported_at=at,
        ingested_at=at,
    )


def _event(*, conversation_id: int, at: datetime, content: str, seq: int) -> AgentConversationEvent:
    return AgentConversationEvent(
        conversation_id=conversation_id,
        batch_id=f"turn-{seq}",
        sequence=seq,
        kind="tool_result",
        payload={
            "call_id": f"call-{seq}",
            "status": "ok",
            "bytes": len(content.encode("utf-8")),
            "content": content,
        },
        source_event_id=f"probe-{uuid.uuid4()}",
        created_at=at,
    )


async def _cleanup() -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "delete from agent_conversation_events where conversation_id in "
                "(select id from agent_conversation where agent_id = :aid)"
            ),
            {"aid": PROBE_AGENT_ID},
        )
        await session.execute(
            text("delete from agent_conversation where agent_id = :aid"),
            {"aid": PROBE_AGENT_ID},
        )
        await session.execute(
            text("delete from run_prompt where agent_id = :aid"), {"aid": PROBE_AGENT_ID}
        )


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def seeded() -> AsyncIterator[None]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"上下文清理真库契约需要 Postgres（backend/.env 的 DATABASE_URL）：{exc}")

    await _cleanup()
    async with session_scope() as session:
        conversation = AgentConversation(agent_id=PROBE_AGENT_ID, title="probe")
        session.add(conversation)
        await session.flush()
        # 5 条超期 run_prompt（验分批：batch_size=2 时 3 批）+ 1 条未超期
        session.add_all(
            [
                _run_prompt_row(session_id=_sid(), at=OLD, content=f"旧正文-{i}")
                for i in range(5)
            ]
        )
        session.add(_run_prompt_row(session_id=_sid(), at=FRESH, content="新正文"))
        session.add_all(
            [
                _event(conversation_id=conversation.id, at=OLD, content=BIG_TEXT, seq=1),
                _event(conversation_id=conversation.id, at=OLD, content=BIG_TEXT, seq=2),
                # 未超期的大字段 + 超期但没超 8KB 的，都不该被碰
                _event(conversation_id=conversation.id, at=FRESH, content=BIG_TEXT, seq=3),
                _event(conversation_id=conversation.id, at=OLD, content="ok", seq=4),
            ]
        )
    yield
    await _cleanup()


async def _run(*, dry_run: bool, batch_size: int = 2) -> dict:
    async with session_scope() as session:
        service = PurgeAgentContext(
            SqlContextCleanupRepository(session),
            retention_days=30,
            batch_size=batch_size,
            dry_run=dry_run,
            agent_ids=[PROBE_AGENT_ID],
        )
        return (await service.execute(now=NOW)).fact


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_dry_run_reports_hits_without_touching_data(seeded: None) -> None:
    fact = await _run(dry_run=True)
    assert fact["dry_run"] is True
    assert fact["tables"]["run_prompt"]["hit"] == 5
    assert fact["tables"]["run_prompt"]["processed"] == 0
    assert fact["tables"]["agent_conversation_events"]["hit"] == 2
    assert fact["tables"]["agent_conversation_events"]["processed"] == 0

    async with session_scope() as session:
        rows = (
            await session.execute(
                select(RunPrompt.content).where(
                    RunPrompt.agent_id == PROBE_AGENT_ID,
                    RunPrompt.ingested_at == OLD,
                )
            )
        ).scalars().all()
        assert all(row for row in rows), "dry-run 不许清正文"
        event_contents = dict(
            (
                await session.execute(
                    text(
                        "select e.sequence, e.payload->>'content' from agent_conversation_events e "
                        "join agent_conversation c on c.id = e.conversation_id "
                        "where c.agent_id = :aid"
                    ),
                    {"aid": PROBE_AGENT_ID},
                )
            ).all()
        )
        for seq in (1, 2, 3):
            assert len(event_contents[seq].encode("utf-8")) == 9000
        assert event_contents[4] == "ok"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_real_run_purges_body_keeps_metadata_and_respects_batch(seeded: None) -> None:
    fact = await _run(dry_run=False, batch_size=2)
    prompt_stat = fact["tables"]["run_prompt"]
    assert prompt_stat == {
        "scanned": 5,
        "hit": 5,
        "processed": 5,
        "batches": 3,  # 2+2+1
        "skipped_batches": 0,
    }
    event_stat = fact["tables"]["agent_conversation_events"]
    assert event_stat["processed"] == 2
    assert event_stat["batches"] == 1

    async with session_scope() as session:
        rows = (
            await session.execute(
                select(RunPrompt)
                .where(RunPrompt.agent_id == PROBE_AGENT_ID)
                .order_by(RunPrompt.id)
            )
        ).scalars().all()
        old_rows = [row for row in rows if row.ingested_at == OLD]
        fresh_row = next(row for row in rows if row.ingested_at == FRESH)
        for row in old_rows:
            assert row.content == ""
            assert row.truncated is True
            # 元数据全留：字数/sha/token/verdict 都还在
            assert row.content_chars > 0
            assert row.content_sha256 == "z" * 64
            assert row.session_info["total_tokens"] == 123
            assert row.session_info["verdict"] == "首轮全量"
            # 清理时间与 sections 去区间
            assert row.session_info["purged_at"].startswith("2026-11-26T04:10")
            assert row.sections == [
                {"key": "who", "title": "你是谁", "source": "static"},
                {"key": "situation", "title": "盘面", "source": "market"},
            ]
        assert fresh_row.content == "新正文"
        assert "purged_at" not in fresh_row.session_info

        events = (
            await session.execute(
                select(AgentConversationEvent)
                .where(
                    AgentConversationEvent.conversation_id.in_(
                        select(AgentConversation.id).where(
                            AgentConversation.agent_id == PROBE_AGENT_ID
                        )
                    )
                )
                .order_by(AgentConversationEvent.sequence)
            )
        ).scalars().all()
        old_big = [event for event in events if event.created_at == OLD and event.sequence in (1, 2)]
        for event in old_big:
            payload = event.payload
            assert len(payload["content"].encode("utf-8")) <= 8192
            assert payload["truncated"] is True
            assert payload["purged_chars"] == 3000 - len(payload["content"])
            assert payload["purged_at"].startswith("2026-11-26T04:10")
            # 事件本身与元数据原样
            assert payload["call_id"] == f"call-{event.sequence}"
            assert payload["status"] == "ok"
            assert payload["bytes"] == 9000
        fresh_event = next(event for event in events if event.sequence == 3)
        assert len(fresh_event.payload["content"].encode("utf-8")) == 9000
        assert "purged_at" not in fresh_event.payload
        small_event = next(event for event in events if event.sequence == 4)
        assert small_event.payload["content"] == "ok"
        assert "purged_at" not in small_event.payload


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_rerun_is_idempotent(seeded: None) -> None:
    await _run(dry_run=False)
    fact = await _run(dry_run=False)
    assert fact["tables"]["run_prompt"]["hit"] == 0
    assert fact["tables"]["run_prompt"]["batches"] == 0
    assert fact["tables"]["agent_conversation_events"]["hit"] == 0
    assert fact["tables"]["agent_conversation_events"]["batches"] == 0
