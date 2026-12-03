"""`batch_scope` 的真库语义：`owned` / `foreign` / `expired` 三分不能混。

假仓储单测（`tests/test_turn_stream.py`）钉的是用例层行为：过期 batch 幂等、
跨 agent 仍 409。这里钉 SQL 本身——两条归属来源（事件 / `chat_message`）的并集，
以及「一条凭据都没有」不能被误判成 `foreign`。

库不可用整个文件 skip（与 `tests/test_active_turn_index_db.py` 同口径）。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.agent.application.turns import GetTurnCancel, RequestTurnCancel
from app.agent.infrastructure.sql_repository import SqlConversationRepository
from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"


async def _add_event(agent_id: uuid.UUID, batch_id: str) -> None:
    """落一条 turn 事件：事件行是平台唤醒 / 群聊 batch 的唯一归属凭据。"""
    async with session_scope() as session:
        row = await session.execute(
            text("insert into agent_conversation (agent_id) values (:agent_id) returning id"),
            {"agent_id": agent_id},
        )
        conversation_id = row.scalar_one()
        await session.execute(
            text(
                "insert into agent_conversation_events "
                "(conversation_id, batch_id, sequence, kind, payload, source_event_id) "
                "values (:cid, :batch_id, 1, 'progress', '{}'::jsonb, :source)"
            ),
            {"cid": conversation_id, "batch_id": batch_id, "source": f"{batch_id}:ack"},
        )
        await session.commit()


async def _add_chat_message(agent_id: uuid.UUID, batch_id: str) -> None:
    """落一条 user 消息：刚发出、listener 还没写事件时 `chat_message` 是归属凭据。"""
    async with session_scope() as session:
        await session.execute(
            text(
                "insert into chat_message (agent_id, role, content, batch_id) "
                "values (:agent_id, 'user', 'ping', :batch_id)"
            ),
            {"agent_id": agent_id, "batch_id": batch_id},
        )
        await session.commit()


async def _scope(agent_id: uuid.UUID, batch_id: str) -> str:
    async with session_scope() as session:
        return await SqlConversationRepository(session).batch_scope(
            agent_id=agent_id, batch_id=batch_id
        )


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def agents() -> AsyncIterator[tuple[uuid.UUID, uuid.UUID]]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1 from agent_conversation limit 1"))
            await session.execute(text("select 1 from chat_message limit 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库/没迁移都只表示本机跑不了真库用例
        pytest.skip(f"batch 归属真库用例需要 Postgres + alembic head：{exc}")

    mine, other = uuid.uuid4(), uuid.uuid4()
    try:
        yield mine, other
    finally:
        async with session_scope() as session:
            # 事件行随会话级联删除；这里补 chat_message
            await session.execute(
                text("delete from agent_conversation where agent_id in (:a, :b)"),
                {"a": mine, "b": other},
            )
            await session.execute(
                text("delete from chat_message where agent_id in (:a, :b)"),
                {"a": mine, "b": other},
            )
            await session.commit()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_event_row_marks_owner(agents: tuple[uuid.UUID, uuid.UUID]) -> None:
    mine, other = agents
    batch_id = f"turn-{uuid.uuid4().hex}"
    await _add_event(mine, batch_id)

    assert await _scope(mine, batch_id) == "owned"
    # 同一个 batch 在别的 agent 身份下就是越权，不能因为「查得到」就放行
    assert await _scope(other, batch_id) == "foreign"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_chat_message_marks_owner(agents: tuple[uuid.UUID, uuid.UUID]) -> None:
    mine, other = agents
    batch_id = f"turn-{uuid.uuid4().hex}"
    await _add_chat_message(mine, batch_id)

    assert await _scope(mine, batch_id) == "owned"
    assert await _scope(other, batch_id) == "foreign"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_unknown_batch_is_expired_not_foreign(
    agents: tuple[uuid.UUID, uuid.UUID],
) -> None:
    mine, other = agents
    batch_id = f"turn-run-{uuid.uuid4().int}"

    # 平台唤醒的 `turn-run-{run_id}` 在写出第一条事件前就是这个状态：正常时序，
    # 必须判 expired（幂等忽略），不能判 foreign（409 域错误）
    assert await _scope(mine, batch_id) == "expired"
    assert await _scope(other, batch_id) == "expired"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_owned_wins_when_batch_has_rows_on_both_sides(
    agents: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """历史脏数据（同一 batch 在两边都有事件）不能把本 agent 的轮次也判成越权。"""
    mine, other = agents
    batch_id = f"turn-{uuid.uuid4().hex}"
    await _add_event(mine, batch_id)
    await _add_chat_message(other, batch_id)

    assert await _scope(mine, batch_id) == "owned"
    assert await _scope(other, batch_id) == "owned"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_expired_batch_cancel_is_idempotent_end_to_end(
    agents: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """真库链路：过期 batch 的取消 / 轮询都不抛错、不写事件、不建会话。"""
    _mine, other = agents
    batch_id = f"turn-{uuid.uuid4().hex}"

    async with session_scope() as session:
        repo = SqlConversationRepository(session)
        fact = await RequestTurnCancel(repo).execute(agent_id=other, batch_id=batch_id)
        state = await GetTurnCancel(repo).execute(agent_id=other, batch_id=batch_id)
        await session.commit()

    assert fact == {"batch_id": batch_id, "cancelled": False, "reason": "expired"}
    assert state == {"batch_id": batch_id, "cancelled": False, "finished": False}

    async with session_scope() as session:
        rows = (
            await session.execute(
                text("select 1 from agent_conversation where agent_id = :agent_id"),
                {"agent_id": other},
            )
        ).first()
    assert rows is None, "过期 batch 不该给 agent 建空会话"
