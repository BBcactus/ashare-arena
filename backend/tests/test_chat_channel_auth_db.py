"""chat 通道的写侧身份边界（item 92，审计 P2-4 / item 91 家族）。

两条口子：

1. `POST /chat/messages/agent` 允许 agent 自报 `role=user`，等于让 agent 往用户的
   气泡里写话（前端按 role 渲染，用户会把它当自己的消息）。
2. `/chat/acp-reuse`、`/chat/commands`、`/turns/{id}/cancel` 仍接受 agent apikey，
   审计却固定记 `actor_type=owner`——agent 能替 owner 做会话级操作且留假账。

修法：`/chat/messages/agent` 强制 `role != user`（agent/system 保留；listener 回灌
不受影响）；三个会话控制路由改挂 `OwnerIdentityDep`（用户 JWT 或 dev 无凭证兜底），
agent apikey 一律 403、审计 actor_type=owner。

真库 + 真 app：审计要与身份一致，必须读回 `audit_log` 行。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.shared.infra.db import session_scope
from app.shared.kernel.jwt import encode_token

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

PREFIX = "item92c-"


class Fixture(NamedTuple):
    agent_id: uuid.UUID
    agent_principal_id: uuid.UUID
    owner_user_id: uuid.UUID
    owner_principal_id: uuid.UUID
    apikey: str
    jwt: str


async def _create() -> Fixture:
    from app.identity.application.agents import IssueApiKey
    from app.identity.infrastructure.sql_repository import SqlIdentityRepository

    tag = f"{PREFIX}{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        owner_principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('user', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        owner_user_id = (
            await session.execute(
                text(
                    "INSERT INTO user_account "
                    "(principal_id, username, password_hash, display_name, status) "
                    "VALUES (:pid, :username, 'x', :tag, 'active') RETURNING id"
                ),
                {"pid": owner_principal_id, "username": tag, "tag": tag},
            )
        ).scalar_one()
        agent_principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                    "owner_user_id, engine, status) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, :owner, 'claude', 'active') "
                    "RETURNING id"
                ),
                {
                    "pid": agent_principal_id,
                    "name": tag,
                    "ns": f"agent.{tag}",
                    "owner": owner_user_id,
                },
            )
        ).scalar_one()
        apikey, _key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name=tag, ttl_days=1
        )
        await session.commit()

    jwt, _expires = encode_token(
        subject=owner_principal_id,
        claims={"uid": str(owner_user_id), "name": tag},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
    )
    return Fixture(
        agent_id=agent_id,
        agent_principal_id=agent_principal_id,
        owner_user_id=owner_user_id,
        owner_principal_id=owner_principal_id,
        apikey=apikey,
        jwt=jwt,
    )


async def _drop(fixture: Fixture) -> None:
    params = {
        "aid": fixture.agent_id,
        "aid_s": str(fixture.agent_id),
        "apid": fixture.agent_principal_id,
        "opid": fixture.owner_principal_id,
        "uid": fixture.owner_user_id,
    }
    statements = [
        "DELETE FROM agent_conversation WHERE agent_id = :aid",
        "DELETE FROM chat_message WHERE agent_id = :aid",
        (
            "DELETE FROM audit_log WHERE subject_id = :aid_s "
            "AND action IN ('chat.acp_reuse', 'chat.command.new', "
            "'chat.command.resume', 'turn.cancel')"
        ),
        "DELETE FROM apikey WHERE principal_id = :apid",
        "DELETE FROM agent WHERE id = :aid",
        "DELETE FROM user_account WHERE id = :uid",
        "DELETE FROM principal WHERE id IN (:apid, :opid)",
    ]
    async with session_scope() as session:
        for sql in statements:
            await session.execute(text(sql), params)
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def fixture(api_client: AsyncClient) -> AsyncIterator[Fixture]:
    created = await _create()
    try:
        yield created
    finally:
        await _drop(created)


def _key_headers(fixture: Fixture) -> dict[str, str]:
    return {"Authorization": f"Bearer {fixture.apikey}"}


def _jwt_headers(fixture: Fixture) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {fixture.jwt}",
        "X-Arena-Agent": str(fixture.agent_id),
    }


async def _messages_with_content(agent_id: uuid.UUID, content: str) -> list[dict]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT id, role, content FROM chat_message "
                    "WHERE agent_id = :aid AND content = :content"
                ),
                {"aid": agent_id, "content": content},
            )
        ).mappings().all()
    return [dict(row) for row in rows]


async def _audit_rows(agent_id: uuid.UUID, action: str) -> list[dict]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT actor_type, actor_id, action, result FROM audit_log "
                    "WHERE subject_id = :sid AND action = :action ORDER BY id"
                ),
                {"sid": str(agent_id), "action": action},
            )
        ).mappings().all()
    return [dict(row) for row in rows]


# ------------------------------------------------- `/chat/messages/agent` 角色


async def test_agent_reply_cannot_forge_user_role(
    api_client: AsyncClient, fixture: Fixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "api_auth_required", True)
    content = f"{PREFIX}forged user bubble"

    response = await api_client.post(
        "/api/v1/chat/messages/agent",
        json={"content": content, "role": "user"},
        headers=_key_headers(fixture),
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "chat.role_forbidden"
    assert await _messages_with_content(fixture.agent_id, content) == []


@pytest.mark.parametrize("role", ["agent", "system"])
async def test_agent_reply_agent_and_system_roles_still_work(
    api_client: AsyncClient, fixture: Fixture, monkeypatch, role: str
) -> None:
    monkeypatch.setattr(settings, "api_auth_required", True)

    response = await api_client.post(
        "/api/v1/chat/messages/agent",
        json={"content": f"{PREFIX}{role} message", "role": role},
        headers=_key_headers(fixture),
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["fact"]["role"] == role


# ------------------------------------------------------- 会话控制路由只认人


async def test_agent_apikey_cannot_toggle_acp_reuse(
    api_client: AsyncClient, fixture: Fixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "api_auth_required", True)

    response = await api_client.put(
        "/api/v1/chat/acp-reuse", json={"enabled": False}, headers=_key_headers(fixture)
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "auth.forbidden"


async def test_agent_apikey_cannot_run_chat_commands(
    api_client: AsyncClient, fixture: Fixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "api_auth_required", True)

    response = await api_client.post(
        "/api/v1/chat/commands", json={"text": "/new"}, headers=_key_headers(fixture)
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "auth.forbidden"


async def test_agent_apikey_cannot_cancel_turn(
    api_client: AsyncClient, fixture: Fixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "api_auth_required", True)

    response = await api_client.post(
        f"/api/v1/turns/{PREFIX}batch/cancel", headers=_key_headers(fixture)
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "auth.forbidden"


async def test_user_jwt_toggles_acp_reuse_with_owner_audit(
    api_client: AsyncClient, fixture: Fixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "api_auth_required", True)

    response = await api_client.put(
        "/api/v1/chat/acp-reuse", json={"enabled": True}, headers=_jwt_headers(fixture)
    )

    assert response.status_code == 200, response.text
    rows = await _audit_rows(fixture.agent_id, "chat.acp_reuse")
    assert len(rows) == 1
    assert rows[0]["actor_type"] == "owner"
    assert rows[0]["result"] == "success"


async def test_user_jwt_runs_chat_command_with_owner_audit(
    api_client: AsyncClient, fixture: Fixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "api_auth_required", True)

    response = await api_client.post(
        "/api/v1/chat/commands", json={"text": "/new"}, headers=_jwt_headers(fixture)
    )

    assert response.status_code == 200, response.text
    rows = await _audit_rows(fixture.agent_id, "chat.command.new")
    assert len(rows) == 1
    assert rows[0]["actor_type"] == "owner"


async def test_user_jwt_can_request_turn_cancel(
    api_client: AsyncClient, fixture: Fixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "api_auth_required", True)

    response = await api_client.post(
        f"/api/v1/turns/{PREFIX}batch/cancel", headers=_jwt_headers(fixture)
    )

    assert response.status_code == 200, response.text
    # 过期 batch 是幂等成功（没有可中断的轮次），与凭证无关
    assert response.json()["data"]["fact"]["cancelled"] is False


async def test_dev_fallback_still_drives_chat_controls(
    api_client: AsyncClient, fixture: Fixture, monkeypatch
) -> None:
    """本机开发便利（显式 dev 环境 + api_auth_required=false）不回归。"""
    monkeypatch.setattr(settings, "api_auth_required", False)
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "dev_principal_id", fixture.agent_principal_id)

    response = await api_client.put(
        "/api/v1/chat/acp-reuse", json={"enabled": True}
    )

    assert response.status_code == 200, response.text
    rows = await _audit_rows(fixture.agent_id, "chat.acp_reuse")
    assert len(rows) == 1
    assert rows[0]["actor_type"] == "owner"
