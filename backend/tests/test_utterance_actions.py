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
    open_promise_action_exists,
    pending_unclosed_promises,
    record_reply_actions,
    render_unclosed_actions,
    render_unclosed_actions_anchor,
    resolve_actions,
)
from app.agent.domain.verbal_commitment import extract_utterance_actions
from app.agent.infrastructure.models import AgendaItem, AgentCommitment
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


@pytest.mark.asyncio(loop_scope="session")
async def test_action_metrics_overdue_uses_open_occurrence_not_initial_due() -> None:
    async with _session() as session:
        agent_id = await _agent(session)
        now = now_cn()
        commitment = AgentCommitment(
            id=f"cm-{uuid.uuid4().hex}",
            agent_id=agent_id,
            owner_user_id=uuid.uuid4(),
            title="循环承诺",
            cadence="every_trading_day",
            due_at=now - timedelta(days=3),
            execution_window_seconds=3600,
            required_tools=[],
            required_artifacts=[],
            created_by="agent",
            created_at=now,
            updated_at=now,
        )
        session.add(commitment)
        await session.flush()
        session.add(
            AgendaItem(
                agent_id=agent_id,
                kind="plan",
                question="下一次",
                due_at=now + timedelta(days=1),
                status="pending",
                commitment_id=commitment.id,
            )
        )
        await session.flush()
        metrics = await action_metrics(session, agent_id=agent_id)
        assert metrics["commitments_active"] == 1
        assert metrics["commitments_overdue"] == 0

        session.add(
            AgendaItem(
                agent_id=agent_id,
                kind="plan",
                question="已过期",
                due_at=now - timedelta(hours=1),
                status="pending",
                commitment_id=commitment.id,
            )
        )
        await session.flush()
        metrics = await action_metrics(session, agent_id=agent_id)
        assert metrics["commitments_overdue"] == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_open_promise_action_existence_checks_agent_kind_and_status() -> None:
    async with _session() as session:
        agent_id = await _agent(session)
        other = await _agent(session)
        rows = await record_reply_actions(
            session,
            agent_id=agent_id,
            message_id=303,
            text="明早9:30我帮你查一下大盘情绪。",
            tool_names=[],
        )
        aid = rows[0]["id"]
        assert await open_promise_action_exists(session, agent_id=agent_id, action_id=aid)
        assert not await open_promise_action_exists(session, agent_id=other, action_id=aid)
        assert not await open_promise_action_exists(session, agent_id=agent_id, action_id=99999999)


def test_unclosed_actions_anchor_is_compact_and_counts_pending_items() -> None:
    actions = [
        {"id": 7, "kind": "promise", "text": "明早9:30核对集合竞价弱转强，并写进复盘文件。"},
        {"id": 8, "kind": "decision", "text": "今夜外围大跌，明早大概率低开，先看承接再决定。"},
    ]
    commitments = [
        {"id": "cm-1", "title": "盘前核对持仓风险", "cadence": "every_trading_day", "due_at": "2026-12-30"},
    ]
    full = render_unclosed_actions(actions, commitments)
    anchor = render_unclosed_actions_anchor(actions, commitments)
    assert anchor
    assert len(anchor) < len(full)
    assert "未结动作 2 条" in anchor and "promise 1" in anchor and "decision 1" in anchor
    assert "活跃承诺 1 条" in anchor
    assert "明早9:30核对集合竞价" not in anchor
    assert "wake.unclosed_promises" in anchor
    assert render_unclosed_actions_anchor([], []) == ""


@pytest.mark.asyncio
async def test_unclosed_promises_gate_default_off_and_opt_in(monkeypatch) -> None:
    """收尾校验默认不拦截；只有显式开启开关时才以 wake.unclosed_promises 拦截。"""
    from types import SimpleNamespace

    from app.shared.events.api import routes as routes_module
    from app.shared.events.domain.models import WakeOutcome
    from app.shared.kernel.errors import Conflict

    async def pending(session, *, agent_id, now=None):
        return [{"id": 7, "kind": "promise"}]

    monkeypatch.setattr(routes_module, "pending_unclosed_promises", pending)
    args = {
        "agent_id": uuid.uuid4(),
        "attempt_executed": True,
        "failed": False,
        "outcome": WakeOutcome.ACTED,
    }
    monkeypatch.setattr(
        routes_module, "settings", SimpleNamespace(autonomy_promise_gate_enabled=False)
    )
    await routes_module._check_unclosed_promises(None, **args)

    monkeypatch.setattr(
        routes_module, "settings", SimpleNamespace(autonomy_promise_gate_enabled=True)
    )
    with pytest.raises(Conflict) as exc:
        await routes_module._check_unclosed_promises(None, **args)
    assert exc.value.code == "wake.unclosed_promises"
