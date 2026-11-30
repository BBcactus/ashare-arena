"""`/chat/active-turn` 的轮次序号真库链路（item 316 后端补字段）。

纯口径单测在 `tests/test_active_turn.py`；这里只测假表测不出来的东西：

1. 迁移真的建出了 `run_record.room_id`，SQL 计数（`count(*)` + 索引第前缀）往返正常；
2. 「第 N 轮」= 同一对话里本轮之前已有的 run 行数 + 1，跑完的轮留在表里继续占号；
3. **失败/超时的轮也占号**——用户看得到那一轮，序号不能倒退；
4. DM（`room_id IS NULL`）与群聊（`room_id = X`）分开计数；
5. 序列化：`data.fact` 真的带 `turn_index`，没有在跑的轮时为 `None`。

库不可用整个文件 skip（与 `conftest.api_client` 同口径）。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.identity.api.deps import require_agent
from app.shared.infra.db import session_scope
from tests.identity_fixtures import principal_uuid

LOOP_SCOPE = "session"
BASE_PRINCIPAL = 31600100
ROOM_ID = 90316


class Env:
    def __init__(self, client: AsyncClient, agent_id: int) -> None:
        self.client = client
        self.agent_id = agent_id

    async def add_run(
        self, *, state: str = "ok", room_id: int | None = None, origin: str = "rule"
    ) -> int:
        """直接落一行 `run_record`（跳过唤醒链路：本用例只关心计数与序列化）。"""
        async with session_scope() as session:
            row = await session.execute(
                text(
                    "insert into run_record (agent_id, session_id, state, room_id, origin) "
                    "values (:agent_id, :session_id, :state, :room_id, :origin) returning id"
                ),
                {
                    "agent_id": self.agent_id,
                    "session_id": f"wake:{uuid.uuid4().int % 10**9}",
                    "state": state,
                    "room_id": room_id,
                    "origin": origin,
                },
            )
            run_id = row.scalar_one()
            await session.commit()
        return int(run_id)

    async def active_turn(self) -> dict[str, Any]:
        response = await self.client.get("/api/v1/chat/active-turn")
        body = response.json()
        assert response.status_code == 200, body
        assert body["code"] == 0, body
        return body["data"]["fact"]


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def env() -> AsyncIterator[Env]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1 from run_record limit 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库/没迁移都只表示本机跑不了真库用例
        pytest.skip(f"active-turn 轮次序号真库用例需要 Postgres + alembic head：{exc}")

    from app.main import app

    suffix = uuid.uuid4().hex[:8]
    async with session_scope() as session:
        row = await session.execute(
            text(
                "insert into agent (principal_id, name, role, memory_namespace) "
                "values (:principal, :name, 'tester', :ns) returning id"
            ),
            {
                "principal": principal_uuid(BASE_PRINCIPAL),
                "name": f"turn-index-{suffix}",
                "ns": f"turn-index-{suffix}",
            },
        )
        agent_id = row.scalar_one()
        await session.commit()

    app.dependency_overrides[require_agent] = lambda: SimpleNamespace(
        agent=SimpleNamespace(id=agent_id), principal=SimpleNamespace(id=1)
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield Env(client, agent_id)
    finally:
        app.dependency_overrides.pop(require_agent, None)
        async with session_scope() as session:
            await session.execute(
                text("delete from run_record where agent_id = :agent_id"),
                {"agent_id": agent_id},
            )
            await session.execute(
                text("delete from agent where id = :agent_id"), {"agent_id": agent_id}
            )
            await session.commit()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_first_turn_is_one(env: Env) -> None:
    run_id = await env.add_run(state="running")

    fact = await env.active_turn()

    assert fact["batch_id"] == f"turn-run-{run_id}"
    assert fact["turn_index"] == 1


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_completed_and_failed_turns_still_take_a_number(env: Env) -> None:
    await env.add_run(state="ok")
    await env.add_run(state="ok")
    # 失败 / 超时的轮用户也看得到，照样占号（序号不倒退、不跳号）
    await env.add_run(state="failed")
    await env.add_run(state="timeout")
    await env.add_run(state="running")

    fact = await env.active_turn()

    assert fact["turn_index"] == 5


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_room_turns_count_inside_their_room_only(env: Env) -> None:
    # DM 里已经跑过 3 轮，群聊里跑过 1 轮
    for _ in range(3):
        await env.add_run(state="ok")
    await env.add_run(state="ok", room_id=ROOM_ID)
    await env.add_run(state="running", room_id=ROOM_ID)

    fact = await env.active_turn()

    # 正在跑的是群聊轮 → 按房间计数，不把 DM 的 3 轮算进来
    assert fact["turn_index"] == 2

    # 群聊轮跑完后，DM 的下一轮仍按 DM 自己的计数走
    await env.add_run(state="running")
    async with session_scope() as session:
        await session.execute(
            text(
                "update run_record set state = 'ok' "
                "where agent_id = :agent_id and state = 'running' and room_id = :room_id"
            ),
            {"agent_id": env.agent_id, "room_id": ROOM_ID},
        )
        await session.commit()

    assert (await env.active_turn())["turn_index"] == 4


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_no_running_turn_exposes_null(env: Env) -> None:
    await env.add_run(state="ok")

    fact = await env.active_turn()

    assert fact == {
        "batch_id": None,
        "session_id": None,
        "origin": None,
        "started_at": None,
        "turn_index": None,
    }
