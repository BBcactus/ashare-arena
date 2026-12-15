"""停用（`agent.status=disabled`）在 owner / 用户 JWT / SSE / 签发四条路径上的收口。

PR #344 评审批次（F1/F2/F3/F5）：`Authenticate` 只挡住了 apikey 通道，其余入口仍有缝：

1. **F1 owner 复活**：`POST /my/agents/{id}/status` 只看目标值，停用后 owner 一改
   `active` 就复活，旧 key 立即 200。`disabled` 是终态（与 admin `agent/application/
   admin_agent_ops.py::UpdateAgentStatus` 同口径 409 `agent.status_terminal`）。
2. **F2 用户 JWT + `X-Arena-Agent`**：`pick_owned_agent` 只挑 id，不看 agent 状态，
   停用 agent 仍能以用户身份读 REST、写笔记、下单（下单甚至走到 409
   `order.session_closed`，说明请求已经越过身份闸）。
3. **F3 SSE 连接快照**：`stream_events` 在建连时读一次 `awake`，之后不再复查；
   停用后长连接仍会推送 wake。
4. **F5 配对码签发**：`IssuePairingCode` 只挡软删，停用 agent 仍能拿到新配对码。

真库 + 真 app（ASGITransport）；DB 不可用时整文件 skip。
"""
from __future__ import annotations

import asyncio
import secrets
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any, NamedTuple
from uuid import UUID

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text
from starlette.requests import Request

from app.agent.application.admin_agent_ops import UpdateAgentStatus
from app.agent.infrastructure.admin_agent_repository import SqlAdminAgentRepository
from app.core.config import settings
from app.identity.api.deps import authenticate_key
from app.identity.application.agents import SetAgentStatus, hash_secret
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.events.api import routes as events_routes
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict
from app.shared.kernel.jwt import encode_token

LOOP_SCOPE = "session"
AGENT_HEADER = "X-Arena-Agent"


class OwnedAgent(NamedTuple):
    agent_id: UUID
    principal_id: UUID
    user_id: UUID
    user_principal_id: UUID
    plain_key: str
    jwt_headers: dict[str, str]
    apikey_headers: dict[str, str]


Spawn = Callable[..., Coroutine[Any, Any, OwnedAgent]]


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def spawn_owned() -> AsyncIterator[Spawn]:
    """造「用户 + 名下 agent + apikey + 用户 JWT」；用例结束按依赖顺序清干净。"""
    created: list[OwnedAgent] = []

    async def _spawn(*, status: str = "active") -> OwnedAgent:
        tag = f"disabled-{uuid.uuid4().hex[:12]}"
        plain = "zt_" + secrets.token_urlsafe(24)
        async with session_scope() as session:
            user_principal_id = (
                (
                    await session.execute(
                        text(
                            "INSERT INTO principal (kind, display_name) "
                            "VALUES ('user', :tag) RETURNING id"
                        ),
                        {"tag": tag},
                    )
                ).scalar_one()
            )
            user_id = (
                (
                    await session.execute(
                        text(
                            "INSERT INTO user_account "
                            "(principal_id, username, password_hash, display_name, status) "
                            "VALUES (:pid, :username, 'x', :tag, 'active') RETURNING id"
                        ),
                        {"pid": user_principal_id, "username": tag, "tag": tag},
                    )
                ).scalar_one()
            )
            principal_id = (
                (
                    await session.execute(
                        text(
                            "INSERT INTO principal (kind, display_name) "
                            "VALUES ('agent', :tag) RETURNING id"
                        ),
                        {"tag": f"{tag}-agent"},
                    )
                ).scalar_one()
            )
            agent_id = (
                (
                    await session.execute(
                        text(
                            "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                            "owner_user_id, status) "
                            "VALUES (:pid, :name, 'trader', :ns, :owner, :status) "
                            "RETURNING id"
                        ),
                        {
                            "pid": principal_id,
                            "name": f"{tag}-agent",
                            "ns": f"agent.{tag}",
                            "owner": user_id,
                            "status": status,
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
        token, _ = encode_token(
            subject=user_principal_id,
            claims={"uid": str(user_id), "name": tag},
            secret=settings.user_jwt_secret,
            ttl_hours=1,
        )
        row = OwnedAgent(
            agent_id=agent_id,
            principal_id=principal_id,
            user_id=user_id,
            user_principal_id=user_principal_id,
            plain_key=plain,
            jwt_headers={"Authorization": f"Bearer {token}"},
            apikey_headers={"Authorization": f"Bearer {plain}"},
        )
        created.append(row)
        return row

    yield _spawn

    async with session_scope() as session:
        for row in reversed(created):
            # 先清唤醒/事件（`status_changed` 会派发 wake，dedupe_key 带 agent id），
            # 再清主体；顺序反了会被外键/唯一键挡住。
            await session.execute(
                text("DELETE FROM wake_queue WHERE agent_id = :aid"),
                {"aid": row.agent_id},
            )
            await session.execute(
                text("DELETE FROM event WHERE dedupe_key LIKE :status"),
                {"status": f"agent.status_changed:{row.agent_id}:%"},
            )
            await session.execute(
                text(
                    "DELETE FROM audit_log WHERE subject_type = 'agent' "
                    "AND subject_id = :sid"
                ),
                {"sid": str(row.agent_id)},
            )
            await session.execute(
                text("DELETE FROM note WHERE agent_id = :aid"), {"aid": row.agent_id}
            )
            await session.execute(
                text("DELETE FROM apikey WHERE principal_id = :pid"),
                {"pid": row.principal_id},
            )
            await session.execute(
                text("DELETE FROM agent WHERE id = :aid"), {"aid": row.agent_id}
            )
            await session.execute(
                text("DELETE FROM user_account WHERE id = :uid"), {"uid": row.user_id}
            )
            for pid in (row.principal_id, row.user_principal_id):
                await session.execute(
                    text("DELETE FROM principal WHERE id = :pid"), {"pid": pid}
                )


async def _set_status(agent_id: UUID, status: str) -> None:
    async with session_scope() as session:
        await session.execute(
            text("UPDATE agent SET status = :status WHERE id = :aid"),
            {"status": status, "aid": agent_id},
        )


async def _agent_status(agent_id: UUID) -> str:
    async with session_scope() as session:
        return str(
            (
                await session.execute(
                    text("SELECT status FROM agent WHERE id = :aid"), {"aid": agent_id}
                )
            ).scalar_one()
        )


async def _count_notes(agent_id: UUID) -> int:
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    text("SELECT count(*) FROM note WHERE agent_id = :aid"),
                    {"aid": agent_id},
                )
            ).scalar_one()
        )


def _agent_headers(owned: OwnedAgent, **extra: str) -> dict[str, str]:
    return {**owned.jwt_headers, AGENT_HEADER: str(owned.agent_id), **extra}


def _note_body() -> dict[str, Any]:
    return {
        "subject": "600000",
        "claim": "停用 agent 不应写进这条",
        "evidence": "认证层拒绝",
        "confidence": 0.5,
    }


# ---------------------------------------------------------------- F1 owner 复活


async def test_owner_cannot_reactivate_disabled_agent_and_old_key_stays_401(
    api_client: AsyncClient, spawn_owned: Spawn
) -> None:
    """停用是终态：owner 改 active 被 409 拒，库里仍是 disabled，旧 key 仍 401。"""
    owned = await spawn_owned()
    await _set_status(owned.agent_id, "disabled")

    response = await api_client.post(
        f"/api/v1/my/agents/{owned.agent_id}/status",
        headers=owned.jwt_headers,
        json={"status": "active"},
    )

    assert response.status_code == 409, response.text
    assert response.json()["data"]["code"] == "agent.status_terminal"
    assert await _agent_status(owned.agent_id) == "disabled"

    old_key = await api_client.get("/api/v1/agent/me", headers=owned.apikey_headers)
    assert old_key.status_code == 401, old_key.text
    assert old_key.json()["data"]["code"] == "agent.disabled"


async def test_owner_can_still_pause_and_resume_active_agent(
    api_client: AsyncClient, spawn_owned: Spawn
) -> None:
    """对照组：`active ↔ paused` 不变（暂停只停唤醒，不是终态）。"""
    owned = await spawn_owned()

    paused = await api_client.post(
        f"/api/v1/my/agents/{owned.agent_id}/status",
        headers=owned.jwt_headers,
        json={"status": "paused"},
    )
    assert paused.status_code == 200, paused.text
    assert await _agent_status(owned.agent_id) == "paused"

    resumed = await api_client.post(
        f"/api/v1/my/agents/{owned.agent_id}/status",
        headers=owned.jwt_headers,
        json={"status": "active"},
    )
    assert resumed.status_code == 200, resumed.text
    assert await _agent_status(owned.agent_id) == "active"

    key_works = await api_client.get("/api/v1/agent/me", headers=owned.apikey_headers)
    assert key_works.status_code == 200, key_works.text


# ---------------------------------------------------------------- F2 用户 JWT 路径


async def test_user_jwt_with_disabled_agent_rejected_on_read(
    api_client: AsyncClient, spawn_owned: Spawn
) -> None:
    owned = await spawn_owned()
    await _set_status(owned.agent_id, "disabled")

    response = await api_client.get("/api/v1/agent/me", headers=_agent_headers(owned))

    # 403 而不是 401：前端 `api.ts` 对 401 清登录态，凭据本身没坏，坏的是 agent 可用性。
    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "agent.disabled"


async def test_user_jwt_with_disabled_agent_rejected_on_write(
    api_client: AsyncClient, spawn_owned: Spawn
) -> None:
    owned = await spawn_owned()
    await _set_status(owned.agent_id, "disabled")

    response = await api_client.post(
        "/api/v1/notes", json=_note_body(), headers=_agent_headers(owned)
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "agent.disabled"
    assert await _count_notes(owned.agent_id) == 0


async def test_user_jwt_with_disabled_agent_rejected_on_order(
    api_client: AsyncClient, spawn_owned: Spawn
) -> None:
    """下单必须在身份闸就被拒 403，不能走到 `409 order.session_closed`。"""
    owned = await spawn_owned()
    await _set_status(owned.agent_id, "disabled")

    response = await api_client.post(
        "/api/v1/order",
        json={"code": "600000", "side": "buy", "price": "10.00", "qty": 100},
        headers=_agent_headers(owned),
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "agent.disabled"


async def test_user_jwt_with_paused_agent_still_works(
    api_client: AsyncClient, spawn_owned: Spawn
) -> None:
    """对照组：暂停只停唤醒，用户 JWT 的读写照旧。"""
    owned = await spawn_owned(status="paused")

    read = await api_client.get("/api/v1/agent/me", headers=_agent_headers(owned))
    assert read.status_code == 200, read.text

    write = await api_client.post(
        "/api/v1/notes", json=_note_body(), headers=_agent_headers(owned)
    )
    assert write.status_code == 200, write.text


# ---------------------------------------------------------------- F5 配对码签发


async def test_pairing_code_refuses_disabled_agent(
    api_client: AsyncClient, spawn_owned: Spawn
) -> None:
    owned = await spawn_owned()
    await _set_status(owned.agent_id, "disabled")

    response = await api_client.post(
        f"/api/v1/my/agents/{owned.agent_id}/pairing-code",
        headers=owned.jwt_headers,
    )

    assert response.status_code == 409, response.text
    assert response.json()["data"]["code"] == "agent.disabled"


# ---------------------------------------------------------------- F3 SSE 快照


async def test_sse_stream_ends_when_agent_disabled(
    spawn_owned: Spawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """建连时快照 active，之后停用：周期复查必须结束流（否则仍推 wake）。"""
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"SSE 停用收口需要真库：{exc}")

    owned = await spawn_owned()
    identity = await authenticate_key(owned.plain_key)
    assert identity is not None

    # 测试里把两个间隔压到毫秒级，保持「连接 → 停用 → 断流」的时序但不等真实 10s。
    monkeypatch.setattr(events_routes, "SSE_TICK_SECONDS", 0.02)
    monkeypatch.setattr(events_routes, "SSE_STATUS_RECHECK_SECONDS", 0.02)

    async def _receive() -> dict[str, str]:
        return {}

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/v1/agent/events/stream",
        "raw_path": b"/api/v1/agent/events/stream",
        "query_string": b"",
        "headers": [
            (b"authorization", owned.apikey_headers["Authorization"].encode()),
        ],
        "server": ("testserver", 80),
        "client": ("testclient", 123),
    }
    request = Request(scope, _receive)
    response = await events_routes.stream_events(
        request, identity, agent_id=owned.agent_id
    )

    async def _drain() -> None:
        async for _chunk in response.body_iterator:
            pass

    task = asyncio.create_task(_drain())
    await asyncio.sleep(0.1)
    assert not task.done(), "停用前流不该自行结束"
    await _set_status(owned.agent_id, "disabled")
    await asyncio.wait_for(task, timeout=5)
    assert task.done() and task.exception() is None

# ---------------------------------------------------------------- P3 作用域 / 并发


async def test_disabled_agent_selection_keeps_user_scoped_routes(
    api_client: AsyncClient, spawn_owned: Spawn
) -> None:
    """策略目录归属用户、不依赖 agent：JWT 选中停用 agent 时 current_actor 回退为
    user actor，`/strategy/playbooks` 保持 200（不能被 401 踢去登录页）。"""
    owned = await spawn_owned()
    await _set_status(owned.agent_id, "disabled")

    response = await api_client.get(
        "/api/v1/strategy/playbooks", headers=_agent_headers(owned)
    )

    assert response.status_code == 200, response.text


async def test_disabled_agent_rejected_on_agent_scope_read_and_write(
    api_client: AsyncClient, spawn_owned: Spawn
) -> None:
    """`require_agent_scope` 对停用 agent 的 outputs 读写都按「停用即全停」拒 403+code。"""
    owned = await spawn_owned()
    await _set_status(owned.agent_id, "disabled")
    headers = _agent_headers(owned)

    read = await api_client.get(
        f"/api/v1/agents/{owned.agent_id}/outputs", headers=headers
    )
    assert read.status_code == 403, read.text
    assert read.json()["data"]["code"] == "agent.disabled"

    write = await api_client.post(
        f"/api/v1/agents/{owned.agent_id}/outputs",
        json={"kind": "diary", "title": "停用不该写入", "content": "x", "slug": "p344"},
        headers=headers,
    )
    assert write.status_code == 403, write.text
    assert write.json()["data"]["code"] == "agent.disabled"


async def test_owner_activation_cannot_override_concurrent_admin_disable(
    spawn_owned: Spawn,
) -> None:
    """owner 读→写必须锁 agent 行：并发管理员停用不能被 owner 的 active 覆盖。

    时序：owner 先拿到行锁（`get_agent_for_update`）并停住 → 管理员发停用
    （UPDATE 排在行锁后）→ owner 写 active 提交 → 管理员随后写 disabled。
    修复前 owner 用无锁 `get_agent` 读 `paused`，管理员停用先提交，owner 再写
    active，终态被覆盖成 active——本用例红。
    """
    owned = await spawn_owned(status="paused")
    read_started = asyncio.Event()
    release = asyncio.Event()

    class _PausingRepo(SqlIdentityRepository):
        def __init__(self, session, *, pause_on_read: bool = True) -> None:
            super().__init__(session)
            self._pause_on_read = pause_on_read
            self._paused = False

        async def _pause(self, agent):
            if self._pause_on_read and not self._paused and agent is not None:
                self._paused = True
                read_started.set()
                await release.wait()
            return agent

        async def get_agent_for_update(self, agent_id):
            return await self._pause(await super().get_agent_for_update(agent_id))

        async def get_agent(self, agent_id):  # 旧实现的路径也停一下（变异守卫）
            return await self._pause(await super().get_agent(agent_id))

    async def _owner_activate() -> str:
        async with session_scope() as session:
            try:
                await SetAgentStatus(_PausingRepo(session)).execute(
                    agent_id=owned.agent_id, status="active"
                )
                return "activated"
            except Conflict as exc:
                return exc.code

    async def _admin_disable():
        await read_started.wait()
        async with session_scope() as session:
            return await UpdateAgentStatus(SqlAdminAgentRepository(session)).execute(
                owned.agent_id, "disabled"
            )

    owner_task = asyncio.create_task(_owner_activate())
    await asyncio.wait_for(read_started.wait(), timeout=5)
    admin_task = asyncio.create_task(_admin_disable())
    # 让管理员的 UPDATE 先排到 owner 持有的行锁上再放行 owner。
    await asyncio.sleep(0.2)
    release.set()
    owner_result = await asyncio.wait_for(owner_task, timeout=10)
    await asyncio.wait_for(admin_task, timeout=10)

    assert await _agent_status(owned.agent_id) == "disabled"
    assert owner_result in ("activated", "agent.status_terminal")
