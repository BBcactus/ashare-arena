"""平台话语→动作台账：抽取、收尾阻塞、登记关联的回归用例。"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.application.utterance_actions import (
    action_metrics,
    link_promise_action,
    open_actions_for_prompt,
    pending_unclosed_promises,
    record_reply_actions,
    render_unclosed_actions,
    resolve_actions,
)
from app.agent.domain.verbal_commitment import extract_utterance_actions
from app.shared.infra.db import get_engine
from app.shared.kernel.time import now_cn


@asynccontextmanager
async def _session():
    try:
        conn = await get_engine().connect()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"需要隔离 Postgres：{exc}")
    transaction = await conn.begin()
    session = AsyncSession(
        bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
    )
    try:
        yield session
    finally:
        await session.close()
        await transaction.rollback()
        await conn.close()


async def _agent(session: AsyncSession) -> uuid.UUID:
    tag = f"act-{uuid.uuid4().hex[:10]}"
    pid = (
        await session.execute(
            text("insert into principal (kind, display_name) values ('agent', :t) returning id"),
            {"t": tag},
        )
    ).scalar_one()
    return (
        await session.execute(
            text(
                "insert into agent (principal_id, name, role, memory_namespace, owner_user_id) "
                "values (:pid, :name, '稳健打板手', :ns, :owner) returning id"
            ),
            {
                "pid": pid,
                "name": tag,
                "ns": f"agent.{tag}",
                "owner": uuid.uuid4(),
            },
        )
    ).scalar_one()


def test_extract_actions_kinds_and_non_actions() -> None:
    now = now_cn()
    text_ = "明早9:30我帮你查一下大盘情绪。如果指数站上3050我就加仓。我判断明天主线还是算力。以后每次复盘先跑wake_brief。"
    items = extract_utterance_actions(text_, now=now)
    kinds = [item["kind"] for item in items]
    assert "promise" in kinds
    assert "trigger" in kinds
    assert "decision" in kinds
    assert "self_directive" in kinds
    assert extract_utterance_actions("今天大盘涨了。", now=now) == []


@pytest.mark.asyncio(loop_scope="session")
async def test_record_gate_resolve_and_link() -> None:
    async with _session() as session:
        agent_id = await _agent(session)
        now = now_cn()
        rows = await record_reply_actions(
            session,
            agent_id=agent_id,
            message_id=101,
            text="明早9:30我帮你查一下大盘情绪。",
            tool_names=[],
            now=now - timedelta(seconds=10),
        )
        assert len(rows) == 1 and rows[0]["kind"] == "promise"
        # 幂等：同一消息同句不重复
        again = await record_reply_actions(
            session,
            agent_id=agent_id,
            message_id=101,
            text="明早9:30我帮你查一下大盘情绪。",
            tool_names=[],
            now=now,
        )
        assert again == []

        pending = await pending_unclosed_promises(session, agent_id=agent_id, now=now)
        assert [item["id"] for item in pending] == [rows[0]["id"]]

        actions, _ = await open_actions_for_prompt(session, agent_id=agent_id)
        rendered = render_unclosed_actions(actions)
        assert "未结动作与承诺" in rendered and f"#{rows[0]['id']}" in rendered

        # 用 promise_add 关联承诺 → 草稿 converted，不再阻塞
        assert await link_promise_action(
            session, agent_id=agent_id, action_id=rows[0]["id"], commitment_id="cm-x"
        )
        assert await pending_unclosed_promises(session, agent_id=agent_id, now=now) == []

        metrics = await action_metrics(session, agent_id=agent_id)
        assert metrics["total_actions"] == 1
        assert metrics["by_status"]["converted"] == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_registered_tool_marks_promise_converted_and_resolve() -> None:
    async with _session() as session:
        agent_id = await _agent(session)
        now = now_cn()
        rows = await record_reply_actions(
            session,
            agent_id=agent_id,
            message_id=202,
            text="明早9:30我帮你查一下大盘情绪。如果站上3050我就加仓。",
            tool_names=["mcp__ashare-arena__promise_add"],
            now=now,
        )
        statuses = {row["kind"]: row["status"] for row in rows}
        assert statuses["promise"] == "converted"
        assert statuses["trigger"] == "open"
        trigger = next(row for row in rows if row["kind"] == "trigger")
        result = await resolve_actions(
            session,
            agent_id=agent_id,
            resolutions=[{"id": trigger["id"], "action": "dismissed", "note": "条件未出现"}],
        )
        assert result["count"] == 1
        assert await pending_unclosed_promises(session, agent_id=agent_id, now=now) == []
