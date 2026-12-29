"""SSE 长连接口令重置复查（P1 评审修复）。

`httpx.ASGITransport` 会把整个响应读完才返回，无限 SSE 用它测会挂；这里直接调路由
返回的 `StreamingResponse.body_iterator`，在真实库上验证三条流式端点：

1. 连接建立后重置口令 → 下一次复查立即推 `auth_revoked` 并关闭，之后不再推任何内容；
2. 撤销前的历史（已推过 / 库里已有）不会被补发；
3. 水位没变时复查不踢掉空闲连接（有效连接继续收到新消息）。
"""
from __future__ import annotations

import asyncio
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from starlette.requests import Request
from starlette.responses import StreamingResponse

from app.agent.api import routes as agent_routes
from app.identity.api import deps as identity_deps
from app.identity.application.admin_users import ResetUserPassword
from app.identity.application.agents import Authenticate, IssueApiKey
from app.identity.application.users import RegisterUser
from app.identity.domain.models import AgentIdentity
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.events.api import routes as event_routes
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_utc

LOOP_SCOPE = "session"
module_loop = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

PASSWORD = "correct-pass-1"
NEW_PASSWORD = "reset-pass-2"
AUTH_REVOKED = "event: auth_revoked"


def _tag() -> str:
    return "sse" + uuid.uuid4().hex[:10]


def _stream_request() -> Request:
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(
        {"type": "http", "method": "GET", "path": "/", "headers": []}, receive
    )


async def _seed_user_and_agent(tag: str) -> tuple[uuid.UUID, uuid.UUID]:
    async with session_scope() as session:
        user = await RegisterUser(SqlIdentityRepository(session)).execute(
            username=tag, password=PASSWORD
        )
        principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :name) RETURNING id"
                ),
                {"name": f"{tag}-agent"},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                    "owner_user_id) VALUES (:pid, :name, '稳健打板手', :ns, :owner) "
                    "RETURNING id"
                ),
                {
                    "pid": principal_id,
                    "name": f"{tag}-agent",
                    "ns": f"agent.{tag}",
                    "owner": user.id,
                },
            )
        ).scalar_one()
    return user.id, agent_id


async def _identity(user_id: uuid.UUID, agent_id: uuid.UUID) -> AgentIdentity:
    async with session_scope() as session:
        repo = SqlIdentityRepository(session)
        agent = await repo.get_agent(agent_id)
        user = await repo.get_user_by_id(user_id)
        assert agent is not None and user is not None
        principal = await repo.get_principal(agent.principal_id)
        assert principal is not None
    return AgentIdentity(
        principal=principal,
        agent=agent,
        api_key_id=None,
        user_id=user.id,
        auth_user_id=user.id,
        auth_version=user.token_version,
    )


async def _login(client: AsyncClient, username: str, password: str = PASSWORD) -> str:
    resp = await client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["access_token"]


async def _issue_key(agent_id: uuid.UUID) -> tuple[str, int]:
    async with session_scope() as session:
        plain, key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name="sse-test"
        )
    return plain, key.id


async def _identity_from_key(plain_key: str) -> AgentIdentity:
    async with session_scope() as session:
        identity = await Authenticate(SqlIdentityRepository(session)).execute(plain_key)
    assert identity is not None
    return identity


async def _revoke_key(key_id: int) -> None:
    async with session_scope() as session:
        await SqlIdentityRepository(session).revoke_api_key(key_id, now_utc())


async def _expire_key(key_id: int) -> None:
    async with session_scope() as session:
        await session.execute(
            text("UPDATE apikey SET expires_at = now() - interval '1 minute' WHERE id = :id"),
            {"id": key_id},
        )


async def _disable_agent(agent_id: uuid.UUID) -> None:
    async with session_scope() as session:
        await session.execute(
            text("UPDATE agent SET status = 'disabled' WHERE id = :id"), {"id": agent_id}
        )


async def _pause_agent(agent_id: uuid.UUID) -> None:
    async with session_scope() as session:
        await session.execute(
            text("UPDATE agent SET status = 'paused' WHERE id = :id"), {"id": agent_id}
        )


async def _soft_delete_agent(agent_id: uuid.UUID) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE agent SET status = 'disabled', deleted_at = now() WHERE id = :id"
            ),
            {"id": agent_id},
        )


async def _seed_platform_agent(tag: str) -> uuid.UUID:
    """平台公共 agent（`owner_user_id IS NULL`）：owner 通道签发的 key 没有用户水位。"""
    async with session_scope() as session:
        principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :name) RETURNING id"
                ),
                {"name": f"{tag}-platform"},
            )
        ).scalar_one()
        return (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace) "
                    "VALUES (:pid, :name, '稳健打板手', :ns) RETURNING id"
                ),
                {"pid": principal_id, "name": f"{tag}-platform", "ns": f"agent.{tag}"},
            )
        ).scalar_one()


async def _reset(
    user_id: uuid.UUID, *, revoke_agent_credentials: bool = True
) -> None:
    async with session_scope() as session:
        await ResetUserPassword(SqlIdentityRepository(session)).execute(
            user_id,
            password=NEW_PASSWORD,
            revoke_agent_credentials=revoke_agent_credentials,
        )


async def _insert_message(agent_id: uuid.UUID, content: str) -> int:
    async with session_scope() as session:
        return (
            await session.execute(
                text(
                    "INSERT INTO chat_message (agent_id, role, content) "
                    "VALUES (:aid, 'user', :content) RETURNING id"
                ),
                {"aid": agent_id, "content": content},
            )
        ).scalar_one()


async def _collect_until_closed(response: StreamingResponse, *, timeout: float) -> str:
    chunks: list[str] = []

    async def drain() -> None:
        async for chunk in response.body_iterator:
            chunks.append(chunk if isinstance(chunk, str) else chunk.decode())

    await asyncio.wait_for(drain(), timeout=timeout)
    return "".join(chunks)


async def _run_and_collect_in_background(response: StreamingResponse):
    task = asyncio.create_task(_collect_until_closed(response, timeout=10))
    await asyncio.sleep(0.2)  # 让生成器进入循环，连接已「建立」
    return task


# ------------------------------------------------------------------ 三条流


@module_loop
async def test_chat_stream_stops_after_password_reset(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    user_id, agent_id = await _seed_user_and_agent(_tag())
    identity = await _identity(user_id, agent_id)
    await _insert_message(agent_id, "before-reset")

    response = agent_routes.stream_chat_messages(
        request=_stream_request(), identity=identity, after_id=0, limit=100
    )
    task = await _run_and_collect_in_background(response)
    await _reset(user_id)
    text_out = await task

    assert AUTH_REVOKED in text_out
    assert text_out.count(AUTH_REVOKED) == 1
    assert '"code": "auth.token_invalid"' in text_out
    # 只断流：撤销后不再推任何消息，也不补发撤销前的历史。
    after_revoke = text_out.split(AUTH_REVOKED, 1)[1]
    assert "event: messages" not in after_revoke
    # 撤销前那条只出现一次（没有重放）
    assert text_out.count("event: messages") == 1


@module_loop
async def test_agent_events_stream_stops_after_password_reset(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(event_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    user_id, agent_id = await _seed_user_and_agent(_tag())
    identity = await _identity(user_id, agent_id)

    request = _stream_request()
    response = await event_routes.stream_events(
        request=request, identity=identity, agent_id=agent_id
    )
    task = await _run_and_collect_in_background(response)
    await _reset(user_id)
    text_out = await task

    assert AUTH_REVOKED in text_out
    assert text_out.count(AUTH_REVOKED) == 1
    assert "event: wake" not in text_out.split(AUTH_REVOKED, 1)[1]


@module_loop
async def test_turn_events_stream_stops_after_password_reset(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    user_id, agent_id = await _seed_user_and_agent(_tag())
    identity = await _identity(user_id, agent_id)

    response = await agent_routes.stream_turn_events(
        batch_id="batch-none",
        identity=identity,
        request=_stream_request(),
        after_sequence=None,
        limit=500,
    )
    task = await _run_and_collect_in_background(response)
    await _reset(user_id)
    text_out = await task

    assert AUTH_REVOKED in text_out
    assert text_out.count(AUTH_REVOKED) == 1


@module_loop
async def test_chat_stream_recheck_keeps_valid_connection_open(
    api_client: AsyncClient, monkeypatch
) -> None:
    """复查只比对水位：版本没变时不会因为周期复查把空闲连接踢掉。"""
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    user_id, agent_id = await _seed_user_and_agent(_tag())
    identity = await _identity(user_id, agent_id)

    response = agent_routes.stream_chat_messages(
        request=_stream_request(), identity=identity, after_id=0, limit=100
    )
    chunks: list[str] = []

    async def drain() -> None:
        async for chunk in response.body_iterator:
            chunks.append(chunk if isinstance(chunk, str) else chunk.decode())

    task = asyncio.create_task(drain())
    try:
        await asyncio.sleep(0.3)
        await _insert_message(agent_id, "still-valid-1")
        # BF3 后复查每轮多一次 agent 取数（0s 间隔用例放大成每轮 3 次 DB 往返）：
        # 等待窗口取两个轮询周期以上，避免网络延迟把「消息最终会推」挤成边界 flaky。
        # 用例意图不变：连接不被误杀、两条消息都不丢。
        await asyncio.sleep(2.4)
        await _insert_message(agent_id, "still-valid-2")
        await asyncio.sleep(2.4)
        assert not task.done(), "有效连接被复查误杀"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    text_out = "".join(chunks)
    assert AUTH_REVOKED not in text_out
    assert "still-valid-1" in text_out
    assert "still-valid-2" in text_out

async def _open_chat_stream(identity: AgentIdentity):
    return agent_routes.stream_chat_messages(
        request=_stream_request(), identity=identity, after_id=0, limit=100
    )


@module_loop
async def test_chat_stream_revokes_identity_built_by_user_identity(
    api_client: AsyncClient, monkeypatch
) -> None:
    """身份由 `deps.user_identity` 真实装配，而不是测试手搓快照。

    `user_identity` 若不再把 `auth_user_id` / `auth_version` 写进 `AgentIdentity`，
    复查会因「无版本绑定」直接放行，本用例拿不到 `auth_revoked` → 必须变红。
    """
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    tag = _tag()
    user_id, agent_id = await _seed_user_and_agent(tag)
    token = await _login(api_client, tag)
    identity = await identity_deps.user_identity(token, str(agent_id))
    assert identity.auth_user_id == user_id
    assert identity.auth_version == 0

    task = await _run_and_collect_in_background(await _open_chat_stream(identity))
    await _reset(user_id)
    text_out = await task

    assert AUTH_REVOKED in text_out
    assert text_out.count(AUTH_REVOKED) == 1


@module_loop
async def test_chat_stream_stops_when_apikey_revoked(
    api_client: AsyncClient, monkeypatch
) -> None:
    """SSE 复查与 `Authenticate` 同判据：key 被显式吊销后立即收流。"""
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    _user_id, agent_id = await _seed_user_and_agent(_tag())
    plain, key_id = await _issue_key(agent_id)
    identity = await _identity_from_key(plain)
    assert identity.api_key_id == key_id

    task = await _run_and_collect_in_background(await _open_chat_stream(identity))
    await _revoke_key(key_id)
    text_out = await task

    assert AUTH_REVOKED in text_out
    assert text_out.count(AUTH_REVOKED) == 1
    assert '"code": "auth.apikey_invalid"' in text_out


@module_loop
async def test_chat_stream_stops_when_apikey_expires(
    api_client: AsyncClient, monkeypatch
) -> None:
    """过期 apikey 的已建立连接同样要在复查时收流。"""
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    _user_id, agent_id = await _seed_user_and_agent(_tag())
    plain, key_id = await _issue_key(agent_id)
    identity = await _identity_from_key(plain)

    task = await _run_and_collect_in_background(await _open_chat_stream(identity))
    await _expire_key(key_id)
    text_out = await task

    assert AUTH_REVOKED in text_out
    assert text_out.count(AUTH_REVOKED) == 1
    assert '"code": "auth.apikey_expired"' in text_out


@module_loop
async def test_chat_stream_stops_when_agent_disabled(
    api_client: AsyncClient, monkeypatch
) -> None:
    """#343 的终态闸同样适用于已建立连接：agent 被停用后下一次复查收流。"""
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    _user_id, agent_id = await _seed_user_and_agent(_tag())
    plain, _key_id = await _issue_key(agent_id)
    identity = await _identity_from_key(plain)

    task = await _run_and_collect_in_background(await _open_chat_stream(identity))
    await _disable_agent(agent_id)
    text_out = await task

    assert AUTH_REVOKED in text_out
    assert text_out.count(AUTH_REVOKED) == 1
    assert '"code": "agent.disabled"' in text_out


@module_loop
async def test_chat_stream_stops_when_agent_deleted(
    api_client: AsyncClient, monkeypatch
) -> None:
    """软删（终态）优先于停用：事件 code 必须是 `agent.deleted`。"""
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    _user_id, agent_id = await _seed_user_and_agent(_tag())
    plain, _key_id = await _issue_key(agent_id)
    identity = await _identity_from_key(plain)

    task = await _run_and_collect_in_background(await _open_chat_stream(identity))
    await _soft_delete_agent(agent_id)
    text_out = await task

    assert AUTH_REVOKED in text_out
    assert text_out.count(AUTH_REVOKED) == 1
    assert '"code": "agent.deleted"' in text_out


@module_loop
async def test_chat_stream_keeps_paused_agent_open(
    api_client: AsyncClient, monkeypatch
) -> None:
    """`paused` 只停唤醒，不拦凭据：已建立连接继续收消息，不被复查误杀。"""
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    _user_id, agent_id = await _seed_user_and_agent(_tag())
    plain, _key_id = await _issue_key(agent_id)
    identity = await _identity_from_key(plain)

    response = await _open_chat_stream(identity)
    chunks: list[str] = []

    async def drain() -> None:
        async for chunk in response.body_iterator:
            chunks.append(chunk if isinstance(chunk, str) else chunk.decode())

    task = asyncio.create_task(drain())
    try:
        await asyncio.sleep(0.2)
        await _pause_agent(agent_id)
        await asyncio.sleep(0.3)
        await _insert_message(agent_id, "paused-but-valid")
        await asyncio.sleep(1.5)
        assert not task.done(), "paused agent 的有效连接被复查误杀"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    text_out = "".join(chunks)
    assert AUTH_REVOKED not in text_out
    assert "paused-but-valid" in text_out


@module_loop
async def test_platform_agent_stream_stops_when_agent_disabled(
    api_client: AsyncClient, monkeypatch
) -> None:
    """平台 agent 没有 owner 水位，SSE 仍要按 key + agent 终态复查（不能提前放行）。"""
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    agent_id = await _seed_platform_agent(_tag())
    plain, _key_id = await _issue_key(agent_id)
    identity = await _identity_from_key(plain)
    assert identity.api_key_id is not None and identity.auth_version is None

    task = await _run_and_collect_in_background(await _open_chat_stream(identity))
    await _disable_agent(agent_id)
    text_out = await task

    assert AUTH_REVOKED in text_out
    assert text_out.count(AUTH_REVOKED) == 1
    assert '"code": "agent.disabled"' in text_out


@module_loop
async def test_platform_agent_stream_stops_when_apikey_revoked(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    agent_id = await _seed_platform_agent(_tag())
    plain, key_id = await _issue_key(agent_id)
    identity = await _identity_from_key(plain)

    task = await _run_and_collect_in_background(await _open_chat_stream(identity))
    await _revoke_key(key_id)
    text_out = await task

    assert AUTH_REVOKED in text_out
    assert text_out.count(AUTH_REVOKED) == 1
    assert '"code": "auth.apikey_invalid"' in text_out


@module_loop
async def test_platform_agent_stream_stops_when_apikey_expires(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    agent_id = await _seed_platform_agent(_tag())
    plain, key_id = await _issue_key(agent_id)
    identity = await _identity_from_key(plain)

    task = await _run_and_collect_in_background(await _open_chat_stream(identity))
    await _expire_key(key_id)
    text_out = await task

    assert AUTH_REVOKED in text_out
    assert text_out.count(AUTH_REVOKED) == 1
    assert '"code": "auth.apikey_expired"' in text_out


@module_loop
async def test_chat_stream_stops_after_password_reset_for_apikey(
    api_client: AsyncClient, monkeypatch
) -> None:
    """apikey 连接在默认全量轮换后收流，code 与 `Authenticate` 一致为 `auth.apikey_stale`。"""
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    user_id, agent_id = await _seed_user_and_agent(_tag())
    plain, _key_id = await _issue_key(agent_id)
    identity = await _identity_from_key(plain)

    task = await _run_and_collect_in_background(await _open_chat_stream(identity))
    await _reset(user_id)
    text_out = await task

    assert AUTH_REVOKED in text_out
    assert text_out.count(AUTH_REVOKED) == 1
    assert '"code": "auth.apikey_stale"' in text_out


@module_loop
async def test_chat_stream_keeps_apikey_when_reset_keeps_credentials(
    api_client: AsyncClient, monkeypatch
) -> None:
    """选择「保留 agent 凭据」时 credential_version 不动，apikey 的已建立流不断。"""
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    user_id, agent_id = await _seed_user_and_agent(_tag())
    plain, _key_id = await _issue_key(agent_id)
    identity = await _identity_from_key(plain)

    response = await _open_chat_stream(identity)
    chunks: list[str] = []

    async def drain() -> None:
        async for chunk in response.body_iterator:
            chunks.append(chunk if isinstance(chunk, str) else chunk.decode())

    task = asyncio.create_task(drain())
    try:
        await asyncio.sleep(0.2)
        await _reset(user_id, revoke_agent_credentials=False)
        await asyncio.sleep(0.3)
        await _insert_message(agent_id, "kept-key-still-valid")
        await asyncio.sleep(1.5)
        assert not task.done(), "保留 agent 凭据的 apikey 连接被复查误杀"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    text_out = "".join(chunks)
    assert AUTH_REVOKED not in text_out
    assert "kept-key-still-valid" in text_out


# ---------------------------------------------------------------- 用户 JWT 流的 agent 终态复查（BF3）


async def _jwt_identity(api_client: AsyncClient, tag: str, agent_id: uuid.UUID):
    """用户 JWT 真实装配的身份（`user_identity` 的 JWT 分支），非手搓快照。"""
    token = await _login(api_client, tag)
    return await identity_deps.user_identity(token, str(agent_id))


@module_loop
async def test_chat_stream_user_jwt_stops_when_agent_disabled(
    api_client: AsyncClient, monkeypatch
) -> None:
    """#344 的终态闸补上用户 JWT 面：管理员停用 agent 后，已建立的用户侧流收流。"""
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    tag = _tag()
    _user_id, agent_id = await _seed_user_and_agent(tag)
    identity = await _jwt_identity(api_client, tag, agent_id)
    assert identity.api_key_id is None and identity.auth_user_id is not None

    task = await _run_and_collect_in_background(await _open_chat_stream(identity))
    await _disable_agent(agent_id)
    text_out = await task

    assert AUTH_REVOKED in text_out
    assert text_out.count(AUTH_REVOKED) == 1
    assert '"code": "agent.disabled"' in text_out


@module_loop
async def test_chat_stream_user_jwt_stops_when_agent_soft_deleted(
    api_client: AsyncClient, monkeypatch
) -> None:
    """软删优先于停用：用户 JWT 流拿到的 code 必须是 `agent.deleted`。"""
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    tag = _tag()
    _user_id, agent_id = await _seed_user_and_agent(tag)
    identity = await _jwt_identity(api_client, tag, agent_id)

    task = await _run_and_collect_in_background(await _open_chat_stream(identity))
    await _soft_delete_agent(agent_id)
    text_out = await task

    assert AUTH_REVOKED in text_out
    assert text_out.count(AUTH_REVOKED) == 1
    assert '"code": "agent.deleted"' in text_out


@module_loop
async def test_turn_events_stream_user_jwt_stops_when_agent_disabled(
    api_client: AsyncClient, monkeypatch
) -> None:
    """`/turns/{batch_id}/events` 与 chat 流同闸：agent 停用即收流。"""
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    tag = _tag()
    _user_id, agent_id = await _seed_user_and_agent(tag)
    identity = await _jwt_identity(api_client, tag, agent_id)

    response = await agent_routes.stream_turn_events(
        batch_id="batch-bf3",
        identity=identity,
        request=_stream_request(),
        after_sequence=None,
        limit=500,
    )
    task = await _run_and_collect_in_background(response)
    await _disable_agent(agent_id)
    text_out = await task

    assert AUTH_REVOKED in text_out
    assert text_out.count(AUTH_REVOKED) == 1
    assert '"code": "agent.disabled"' in text_out


@module_loop
async def test_chat_stream_user_jwt_keeps_paused_agent_open(
    api_client: AsyncClient, monkeypatch
) -> None:
    """`paused` 只停唤醒不拦凭据（与 apikey 面同判据）：用户 JWT 流不能被误杀。"""
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    tag = _tag()
    _user_id, agent_id = await _seed_user_and_agent(tag)
    identity = await _jwt_identity(api_client, tag, agent_id)

    response = await _open_chat_stream(identity)
    chunks: list[str] = []

    async def drain() -> None:
        async for chunk in response.body_iterator:
            chunks.append(chunk if isinstance(chunk, str) else chunk.decode())

    task = asyncio.create_task(drain())
    try:
        await asyncio.sleep(0.2)
        await _pause_agent(agent_id)
        await asyncio.sleep(0.3)
        await _insert_message(agent_id, "jwt-paused-still-open")
        # 同上：JWT 分支复查每轮 3 次 DB 往返，窗口留足两个轮询周期
        await asyncio.sleep(2.4)
        assert not task.done(), "paused agent 的用户 JWT 流被复查误杀"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    text_out = "".join(chunks)
    assert AUTH_REVOKED not in text_out
    assert "jwt-paused-still-open" in text_out


@module_loop
async def test_history_read_still_works_after_agent_soft_delete(
    api_client: AsyncClient,
) -> None:
    """对照既有语义：实时流要停，但只读历史入口（`ReadAgentIdentityDep`）仍 200。"""
    tag = _tag()
    _user_id, agent_id = await _seed_user_and_agent(tag)
    token = await _login(api_client, tag)
    await _insert_message(agent_id, "legacy-content")
    await _soft_delete_agent(agent_id)

    response = await api_client.get(
        "/api/v1/chat/messages",
        headers={"Authorization": f"Bearer {token}", "X-Arena-Agent": str(agent_id)},
    )
    assert response.status_code == 200, response.text
    assert "legacy-content" in response.text
