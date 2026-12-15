"""管理员停用（`agent.status=disabled`）/软删后的 apikey 必须全停。

真实 Postgres + 真实 app（ASGITransport）验证三条对外路径：
1. REST 读（`GET /api/v1/agent/me`）；
2. REST 写（`POST /api/v1/notes`，并且确认没有落行）；
3. MCP 工具调用（`POST /mcp` 的 `tools/call`）。

为什么不是只测 `Authenticate`：停用只改 `agent.status`，key 本身仍是 active，
只有「认证入口统一拒绝」才能让三条路径同时闭嘴；`require_agent` 与
`McpAuthMiddleware` 都走同一个入口，这里从 HTTP 面证明接线没漏。

DB 不可用时整个文件 skip（与 `tests/conftest.py::api_client` 同口径）。
"""
from __future__ import annotations

import json
import secrets
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, NamedTuple
from uuid import UUID

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.identity.application.agents import IssueApiKey, hash_secret
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict, NotFound

LOOP_SCOPE = "session"
MCP_HEADERS = {
    "content-type": "application/json",
    "accept": "application/json, text/event-stream",
}


class TempAgent(NamedTuple):
    agent_id: UUID
    principal_id: UUID
    plain_key: str


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def client() -> AsyncIterator[AsyncClient]:
    from app.main import app

    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"停用认证真库用例需要 backend/.env 的 DATABASE_URL：{exc}")

    # base_url 必须是 Host 白名单内（MCP 传输层在测试里也会校验 Host）
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://127.0.0.1:8700",
        follow_redirects=False,
    ) as http:
        yield http


Spawn = Callable[..., Awaitable[TempAgent]]


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def spawn_agent() -> AsyncIterator[Spawn]:
    """造 principal + agent + active apikey；用例结束按依赖顺序清干净。"""
    created: list[TempAgent] = []

    async def _spawn(*, status: str = "active", deleted: bool = False) -> TempAgent:
        tag = f"disabled-{uuid.uuid4().hex[:12]}"
        plain = "zt_" + secrets.token_urlsafe(24)
        async with session_scope() as session:
            principal_id = (
                (
                    await session.execute(
                        text(
                            "INSERT INTO principal (kind, display_name) "
                            "VALUES ('agent', :tag) RETURNING id"
                        ),
                        {"tag": tag},
                    )
                ).scalar_one()
            )
            agent_id = (
                (
                    await session.execute(
                        text(
                            "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                            "status, deleted_at) "
                            "VALUES (:pid, :name, 'trader', :ns, :status, :deleted) RETURNING id"
                        ),
                        {
                            "pid": principal_id,
                            "name": tag,
                            "ns": f"agent.{tag}",
                            "status": status,
                            "deleted": datetime.now(UTC) if deleted else None,
                        },
                    )
                ).scalar_one()
            )
            await session.execute(
                text(
                    "INSERT INTO apikey (principal_id, key_hash, name) "
                    "VALUES (:pid, :hash, 'disabled-probe')"
                ),
                {"pid": principal_id, "hash": hash_secret(plain)},
            )
        created.append(TempAgent(agent_id=agent_id, principal_id=principal_id, plain_key=plain))
        return created[-1]

    yield _spawn

    async with session_scope() as session:
        for row in reversed(created):
            await session.execute(
                text("DELETE FROM apikey WHERE principal_id = :pid"), {"pid": row.principal_id}
            )
            await session.execute(text("DELETE FROM agent WHERE id = :aid"), {"aid": row.agent_id})
            await session.execute(
                text("DELETE FROM principal WHERE id = :pid"), {"pid": row.principal_id}
            )


async def _set_agent_state(agent_id: UUID, *, status: str, deleted: bool) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE agent SET status = :status, "
                "deleted_at = CASE WHEN :deleted THEN now() ELSE NULL END "
                "WHERE id = :aid"
            ),
            {"status": status, "deleted": deleted, "aid": agent_id},
        )


async def _count_notes(agent_id: UUID) -> int:
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    text("SELECT count(*) FROM note WHERE agent_id = :aid"), {"aid": agent_id}
                )
            ).scalar_one()
        )


def _note_body() -> dict[str, Any]:
    return {
        "subject": "600000",
        "claim": "停用 agent 不应写进这条",
        "evidence": "认证层拒绝",
        "confidence": 0.5,
    }


def _mcp_tool_call() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "note_add",
            "arguments": {
                "claim": "停用 agent 不应调到这个工具",
                "evidence": "认证层拒绝",
                "confidence": 0.5,
            },
        },
    }


async def test_disabled_agent_apikey_rejected_on_rest_read(
    client: AsyncClient, spawn_agent: Spawn
) -> None:
    temp = await spawn_agent()
    await _set_agent_state(temp.agent_id, status="disabled", deleted=False)

    response = await client.get(
        "/api/v1/agent/me", headers={"Authorization": f"Bearer {temp.plain_key}"}
    )

    assert response.status_code == 401, response.text
    assert response.json()["data"]["code"] == "agent.disabled"


async def test_disabled_agent_apikey_rejected_on_rest_write(
    client: AsyncClient, spawn_agent: Spawn
) -> None:
    temp = await spawn_agent()
    await _set_agent_state(temp.agent_id, status="disabled", deleted=False)

    response = await client.post(
        "/api/v1/notes",
        json=_note_body(),
        headers={"Authorization": f"Bearer {temp.plain_key}"},
    )

    assert response.status_code == 401, response.text
    assert response.json()["data"]["code"] == "agent.disabled"
    assert await _count_notes(temp.agent_id) == 0


async def test_disabled_agent_apikey_rejected_on_mcp_tool_call(
    client: AsyncClient, spawn_agent: Spawn
) -> None:
    temp = await spawn_agent()
    await _set_agent_state(temp.agent_id, status="disabled", deleted=False)

    response = await client.post(
        "/mcp",
        content=json.dumps(_mcp_tool_call()),
        headers={**MCP_HEADERS, "Authorization": f"Bearer {temp.plain_key}"},
    )

    assert response.status_code == 401, response.text
    body = response.json()
    # 领域错误码与 REST 同位置（`data.code`），不在顶层另开一份。
    assert body["data"]["code"] == "agent.disabled"
    assert await _count_notes(temp.agent_id) == 0


async def test_soft_deleted_agent_apikey_rejected_with_deleted_code(
    client: AsyncClient, spawn_agent: Spawn
) -> None:
    """删除链路会吊销 key；这里模拟「key 还 active 但 agent 已软删」的残留。"""
    temp = await spawn_agent()
    await _set_agent_state(temp.agent_id, status="disabled", deleted=True)

    response = await client.get(
        "/api/v1/agent/me", headers={"Authorization": f"Bearer {temp.plain_key}"}
    )

    assert response.status_code == 401, response.text
    assert response.json()["data"]["code"] == "agent.deleted"


async def test_issue_api_key_refuses_disabled_and_deleted_agents(
    spawn_agent: Spawn,
) -> None:
    disabled = await spawn_agent(status="disabled")
    async with session_scope() as session:
        with pytest.raises(Conflict) as disabled_exc:
            await IssueApiKey(SqlIdentityRepository(session)).execute(agent_id=disabled.agent_id)
    assert disabled_exc.value.code == "agent.disabled"

    deleted = await spawn_agent(status="disabled", deleted=True)
    async with session_scope() as session:
        with pytest.raises(NotFound) as deleted_exc:
            await IssueApiKey(SqlIdentityRepository(session)).execute(agent_id=deleted.agent_id)
    assert deleted_exc.value.code == "agent.not_owned"


async def test_paused_agent_key_keeps_working_through_resume(
    client: AsyncClient, spawn_agent: Spawn
) -> None:
    """暂停只停唤醒；恢复后同一把 key 立刻可用（disabled 是终态，没有恢复入口）。"""
    temp = await spawn_agent()
    auth = {"Authorization": f"Bearer {temp.plain_key}"}

    first = await client.get("/api/v1/agent/me", headers=auth)
    assert first.status_code == 200, first.text

    await _set_agent_state(temp.agent_id, status="paused", deleted=False)
    paused = await client.get("/api/v1/agent/me", headers=auth)
    assert paused.status_code == 200, paused.text

    await _set_agent_state(temp.agent_id, status="active", deleted=False)
    resumed = await client.get("/api/v1/agent/me", headers=auth)
    assert resumed.status_code == 200, resumed.text
    assert str(resumed.json()["data"]["agent_id"]) == str(temp.agent_id)