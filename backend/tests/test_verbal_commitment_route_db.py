"""口头承诺未登记兜底的路由层回归（item 622 复核缺陷 1）。

事实：listener 每条事件单独 POST `/turns/{batch_id}/events`——正常先 POST
`tool_call(mcp__ashare-arena__commitment_add)`，再单独 POST `done`。判定「本轮有没有
调用登记工具」必须看该 batch 已落库的全部事件（最后一次 `reset` 之后），不能只看本次
请求体，否则真实登记的承诺会被误写 `commitment.verbal_unregistered` 审计。

四类场景：
1. 同 batch 先 POST tool_call(commitment_add) 再单独 POST done(承诺式正文) → 不写审计；
2. 只有 done(承诺式正文)、本轮无登记工具 → 写一条审计（只告警，不拦消息、不改业务）；
3. reset 之前的工具不算本轮 → 写审计；
4. reset 之后调了登记工具 → 不写审计。

真库写入都在外层事务 + savepoint 里，退出统一 rollback（不落共享库残留）。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.api import routes
from app.agent.api.routes import TurnEventBody, TurnEventsBody, append_turn_events
from app.identity.domain.models import AgentIdentity
from app.shared.infra.db import get_engine

OWNER_ID = UUID("33333333-4444-4555-8666-777777777777")
PROMISE_TEXT = "明早9:30我帮你查一下大盘情绪，收盘后再汇总给你。"


@asynccontextmanager
async def _session(monkeypatch: pytest.MonkeyPatch):
    """一次性 PG16：外层事务 + savepoint，退出统一回滚（不写共享库真实数据）。"""
    try:
        conn = await get_engine().connect()
    except Exception as exc:  # noqa: BLE001 - 本机无库时跳过，而不是把用例判红
        pytest.skip(f"口头承诺路由用例需要隔离 Postgres：{exc}")
    transaction = await conn.begin()
    session = AsyncSession(
        bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
    )

    @asynccontextmanager
    async def _scope():
        yield session

    monkeypatch.setattr(routes, "session_scope", _scope)
    try:
        yield session
    finally:
        await session.close()
        await transaction.rollback()
        await conn.close()


async def _spawn(session: AsyncSession) -> UUID:
    tag = f"cm-verbal-{uuid4().hex[:10]}"
    principal_id = (
        await session.execute(
            text(
                "insert into principal (kind, display_name) values ('agent', :tag) returning id"
            ),
            {"tag": tag},
        )
    ).scalar_one()
    agent_id = (
        await session.execute(
            text(
                "insert into agent (principal_id, name, role, memory_namespace, owner_user_id) "
                "values (:pid, :name, '稳健打板手', :ns, :owner) returning id"
            ),
            {"pid": principal_id, "name": tag, "ns": f"agent.{tag}", "owner": OWNER_ID},
        )
    ).scalar_one()
    return agent_id


def _identity(agent_id: UUID) -> AgentIdentity:
    return AgentIdentity(
        principal=None,  # type: ignore[arg-type]  # 路由只用 identity.agent.id
        agent=SimpleNamespace(id=agent_id),  # type: ignore[arg-type]
        api_key_id=None,
    )


def _body(*events: tuple[str, dict]) -> TurnEventsBody:
    return TurnEventsBody(
        events=[
            TurnEventBody(
                kind=kind,
                payload=payload,
                source_event_id=f"verbal-{uuid4().hex}",
            )
            for kind, payload in events
        ]
    )


async def _audit_count(session: AsyncSession, batch_id: str) -> int:
    return (
        await session.execute(
            text(
                "select count(*) from audit_log where action = 'commitment.verbal_unregistered' "
                "and detail->>'batch_id' = :b"
            ),
            {"b": batch_id},
        )
    ).scalar_one()


@pytest.mark.asyncio(loop_scope="session")
async def test_prior_tool_call_in_same_batch_is_not_a_false_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _session(monkeypatch) as session:
        try:
            await session.execute(text("select 1 from audit_log limit 1"))
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"需要隔离测试库 + alembic head：{exc}")
        agent_id = await _spawn(session)
        identity = _identity(agent_id)
        batch_id = f"turn-{uuid4().hex[:8]}"

        # listener 真实顺序：先单独 POST tool_call，再单独 POST done。
        await append_turn_events(
            batch_id,
            _body(
                (
                    "tool_call",
                    {
                        "call_id": "call-commit-1",
                        "name": "mcp__ashare-arena__commitment_add",
                        "status": "ok",
                    },
                )
            ),
            identity,
        )
        result = await append_turn_events(
            batch_id,
            _body(("done", {"text": PROMISE_TEXT})),
            identity,
        )

        assert result["code"] == 0
        fact = result["data"]["fact"]
        assert fact["message"]["content"] == PROMISE_TEXT
        assert fact["tool_names"] == ["mcp__ashare-arena__commitment_add"]
        # 本轮调过登记工具 → 不误报
        assert await _audit_count(session, batch_id) == 0
        # 业务结果不受影响：回复仍物化落库
        saved = (
            await session.execute(
                text(
                    "select content from chat_message where agent_id = :a and batch_id = :b"
                ),
                {"a": agent_id, "b": batch_id},
            )
        ).scalar_one()
        assert saved == PROMISE_TEXT


@pytest.mark.asyncio(loop_scope="session")
async def test_done_alone_with_promise_is_audited_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _session(monkeypatch) as session:
        try:
            await session.execute(text("select 1 from audit_log limit 1"))
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"需要隔离测试库 + alembic head：{exc}")
        agent_id = await _spawn(session)
        identity = _identity(agent_id)
        batch_id = f"turn-{uuid4().hex[:8]}"

        result = await append_turn_events(
            batch_id, _body(("done", {"text": PROMISE_TEXT})), identity
        )
        # 不拦消息：仍正常返回并物化
        assert result["code"] == 0
        assert result["data"]["fact"]["message"]["content"] == PROMISE_TEXT
        assert await _audit_count(session, batch_id) == 1
        row = (
            await session.execute(
                text(
                    "select actor_type, subject_type, result, detail from audit_log "
                    "where action = 'commitment.verbal_unregistered' "
                    "and detail->>'batch_id' = :b"
                ),
                {"b": batch_id},
            )
        ).mappings().one()
        assert row["actor_type"] == "agent"
        assert row["subject_type"] == "agent_conversation"
        assert row["result"] == "success"
        assert row["detail"]["sentence"].startswith("明早9:30")
        assert "commitment_add" in row["detail"]["note"]


@pytest.mark.asyncio(loop_scope="session")
async def test_tool_call_before_reset_does_not_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _session(monkeypatch) as session:
        try:
            await session.execute(text("select 1 from audit_log limit 1"))
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"需要隔离测试库 + alembic head：{exc}")
        agent_id = await _spawn(session)
        identity = _identity(agent_id)

        before_reset = f"turn-{uuid4().hex[:8]}"
        await append_turn_events(
            before_reset,
            _body(
                (
                    "tool_call",
                    {"call_id": "c-old", "name": "mcp__ashare-arena__commitment_add"},
                ),
                ("reset", {}),
                ("done", {"text": PROMISE_TEXT}),
            ),
            identity,
        )
        # reset 清掉了旧工具：本轮没登记 → 要提示
        assert await _audit_count(session, before_reset) == 1

        after_reset = f"turn-{uuid4().hex[:8]}"
        await append_turn_events(
            after_reset,
            _body(
                ("reset", {}),
                (
                    "tool_call",
                    {"call_id": "c-new", "name": "mcp__ashare-arena__commitment_add"},
                ),
                ("done", {"text": PROMISE_TEXT}),
            ),
            identity,
        )
        # reset 之后调了登记工具 → 本轮算已登记
        assert await _audit_count(session, after_reset) == 0


@pytest.mark.asyncio(loop_scope="session")
async def test_repeated_tool_call_in_same_turn_writes_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _session(monkeypatch) as session:
        agent_id = await _spawn(session)
        identity = _identity(agent_id)
        batch_id = f"turn-dup-{uuid4().hex[:8]}"
        body = _body(
            ("tool_call", {"call_id": "dup-1", "name": "agenda_list"}),
            ("tool_call", {"call_id": "dup-2", "name": "agenda_list"}),
            ("done", {"text": "查完了，没有要做的。"}),
        )
        await append_turn_events(batch_id, body, identity)
        rows = (
            await session.execute(
                text(
                    "select detail from audit_log where action = 'turn.repeated_tools' "
                    "and detail->>'batch_id' = :b"
                ),
                {"b": batch_id},
            )
        ).scalars().all()
        assert len(rows) == 1
        assert rows[0]["repeated"] == {"agenda_list": 2}
        assert rows[0]["total_calls"] == 2
        await session.rollback()
