"""用户发消息两条路由的凭证边界（item 91）：agent apikey 不得自提权到 `human.directive`。

审计 P0-1（`/tmp/review-287-adversarial.md`）：`POST /api/v1/chat/messages` 与
`POST /api/v1/messages` 只挂了 `AgentIdentityDep`，agent 拿自己的 apikey 就能让服务端
落一条 `meta.origin=human:{自己}` 的用户消息并投 `human.directive`；认领后
`run_record.access=full`，`agent.autoexec_enabled=false` 与 held 的时段/每日笔数限制
全部绕过。凭证类型就是权限边界，所以这两条「用户发消息」路由只认人的凭证：

- 用户 JWT（`X-Arena-Agent` 选 agent）→ 200，投 `human.directive`、origin `human:{agent_id}`；
- dev 无凭证兜底（`api_auth_required=false`）→ 200，本机开发路径不回归；
- **agent apikey → 403 `auth.forbidden`**，且不落 chat_message / event / wake_queue；
- listener 回灌 `POST /chat/messages/agent` 仍是 agent 通道（apikey 可用），不回归。

真库 + 真 app（`tests/conftest.py` 的 `api_client`）：`human.directive` 的入队要读
`wake_policy`，认领要写 `wake_queue` / `run_record`，origin → access 的推导要回真事件行，
内存 Fake 证明不了这条链路。临时数据自建自清，不碰种子数据。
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

TAG_PREFIX = "item91-"


class Fixture(NamedTuple):
    agent_id: uuid.UUID
    agent_principal_id: uuid.UUID
    owner_user_id: uuid.UUID
    owner_principal_id: uuid.UUID
    apikey: str
    jwt: str


async def _create() -> Fixture:
    """临时用户 + 名下 agent + 订阅 human.directive 的 wake_policy + 两种凭证。"""
    from app.identity.application.agents import IssueApiKey
    from app.identity.infrastructure.sql_repository import SqlIdentityRepository

    tag = f"{TAG_PREFIX}{uuid.uuid4().hex[:10]}"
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
                    "owner_user_id, status) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, :owner, 'active') "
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
        await session.execute(
            text(
                "INSERT INTO wake_policy (agent_id, \"on\") "
                "VALUES (:aid, '[\"human.directive\"]'::jsonb)"
            ),
            {"aid": agent_id},
        )
        # 队列交付闸门要求 listener 心跳在线；夹具模拟健康常驻 listener。
        await session.execute(
            text(
                "INSERT INTO bridge_channel "
                "(agent_id, kind, endpoint, status, last_seen_at, listener_version, "
                " capabilities, skill_version) "
                "VALUES (:aid, 'listener', '', 'connected', now(), '', '[]'::jsonb, '')"
            ),
            {"aid": agent_id},
        )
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
    """按外键反向清干净：run/wake/event → 审计/对话/消息 → 身份。"""
    params = {
        "aid": fixture.agent_id,
        "apid": fixture.agent_principal_id,
        "opid": fixture.owner_principal_id,
        "uid": fixture.owner_user_id,
        "aid_s": str(fixture.agent_id),
    }
    statements = [
        "DELETE FROM run_record WHERE agent_id = :aid",
        "DELETE FROM wake_queue WHERE agent_id = :aid",
        "DELETE FROM subscription_skip WHERE agent_id = :aid",
        # event_delivery / news_batch_event 对 event 是 ON DELETE CASCADE
        "DELETE FROM event WHERE subject_type = 'agent' AND subject_id = :aid_s",
        (
            "DELETE FROM audit_log WHERE actor_id = :aid_s "
            "AND action IN ('chat.directive', 'chat.reply')"
        ),
        "DELETE FROM agent_conversation WHERE agent_id = :aid",
        "DELETE FROM chat_message WHERE agent_id = :aid",
        "DELETE FROM wake_policy WHERE agent_id = :aid",
        "DELETE FROM bridge_channel WHERE agent_id = :aid",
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


async def _user_messages(agent_id: uuid.UUID) -> list[dict]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT id, role, content, meta FROM chat_message "
                    "WHERE agent_id = :aid AND role = 'user' ORDER BY id"
                ),
                {"aid": agent_id},
            )
        ).mappings().all()
    return [dict(row) for row in rows]


async def _directive_events(agent_id: uuid.UUID) -> list[dict]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT id, type, origin, dedupe_key FROM event "
                    "WHERE subject_type = 'agent' AND subject_id = :aid "
                    "AND type = 'human.directive' ORDER BY id"
                ),
                {"aid": str(agent_id)},
            )
        ).mappings().all()
    return [dict(row) for row in rows]


async def _wake_count(agent_id: uuid.UUID) -> int:
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    text("SELECT count(*) FROM wake_queue WHERE agent_id = :aid"),
                    {"aid": agent_id},
                )
            ).scalar_one()
        )


# ------------------------------------------------------- agent apikey 一律 403


async def test_agent_apikey_rejected_on_chat_messages(
    api_client: AsyncClient, fixture: Fixture, monkeypatch
) -> None:
    """严格鉴权实例上，agent apikey 调 `/chat/messages` 必须 403 且不留下任何事实。"""
    monkeypatch.setattr(settings, "api_auth_required", True)

    response = await api_client.post(
        "/api/v1/chat/messages",
        json={"content": "item91 escalation via chat/messages"},
        headers=_key_headers(fixture),
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "auth.forbidden"
    assert await _user_messages(fixture.agent_id) == []
    assert await _directive_events(fixture.agent_id) == []
    assert await _wake_count(fixture.agent_id) == 0


async def test_agent_apikey_rejected_on_messages(
    api_client: AsyncClient, fixture: Fixture, monkeypatch
) -> None:
    """`/messages`（前端幂等入口）同样只认人的凭证。"""
    monkeypatch.setattr(settings, "api_auth_required", True)

    response = await api_client.post(
        "/api/v1/messages",
        json={
            "content": "item91 escalation via /messages",
            "client_message_id": f"{TAG_PREFIX}{uuid.uuid4().hex}",
        },
        headers=_key_headers(fixture),
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "auth.forbidden"
    assert await _user_messages(fixture.agent_id) == []
    assert await _directive_events(fixture.agent_id) == []
    assert await _wake_count(fixture.agent_id) == 0


# ----------------------------------------------------- 人的凭证：JWT / dev 兜底


async def test_user_jwt_sends_directive_and_wake_is_full(
    api_client: AsyncClient, fixture: Fixture, monkeypatch
) -> None:
    """用户 JWT 路径不回归：落库 + `human.directive`，认领后 `access=full`。"""
    monkeypatch.setattr(settings, "api_auth_required", True)

    response = await api_client.post(
        "/api/v1/messages",
        json={
            "content": "item91 owner instruction",
            "client_message_id": f"{TAG_PREFIX}{uuid.uuid4().hex}",
        },
        headers=_jwt_headers(fixture),
    )

    assert response.status_code == 200, response.text
    fact = response.json()["data"]["fact"]
    assert fact["message"]["meta"]["origin"] == f"human:{fixture.agent_id}"
    events = await _directive_events(fixture.agent_id)
    assert len(events) == 1
    assert events[0]["origin"] == f"human:{fixture.agent_id}"

    claim = await api_client.post(
        "/api/v1/wakes/claim", params={"limit": 10}, headers=_key_headers(fixture)
    )
    assert claim.status_code == 200, claim.text
    items = claim.json()["data"]["items"]
    assert len(items) == 1
    assert items[0]["event_type"] == "human.directive"
    assert items[0]["origin"] == f"human:{fixture.agent_id}"
    assert items[0]["access"] == "full"


async def test_dev_fallback_still_sends_directive(
    api_client: AsyncClient, fixture: Fixture, monkeypatch
) -> None:
    """dev 无凭证兜底不回归：`api_auth_required=false` 时匿名仍可发（本机开发路径）。"""
    monkeypatch.setattr(settings, "api_auth_required", False)
    monkeypatch.setattr(settings, "dev_principal_id", fixture.agent_principal_id)

    response = await api_client.post(
        "/api/v1/chat/messages",
        json={"content": "item91 dev fallback instruction"},
    )

    assert response.status_code == 200, response.text
    fact = response.json()["data"]["fact"]
    assert fact["message"]["meta"]["origin"] == f"human:{fixture.agent_id}"
    assert len(await _directive_events(fixture.agent_id)) == 1


# ------------------------------------------------------- 不回归：listener 回灌


async def test_listener_reply_channel_still_accepts_apikey(
    api_client: AsyncClient, fixture: Fixture, monkeypatch
) -> None:
    """`POST /chat/messages/agent` 是 listener 回灌，agent apikey 必须照常可用。"""
    monkeypatch.setattr(settings, "api_auth_required", True)

    response = await api_client.post(
        "/api/v1/chat/messages/agent",
        json={"content": "item91 listener reply", "role": "agent"},
        headers=_key_headers(fixture),
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["fact"]["role"] == "agent"


# ------------------------------------------------------------- 匿名：严格模式 401


@pytest.mark.parametrize("path", ["/api/v1/chat/messages", "/api/v1/messages"])
async def test_anonymous_rejected_when_auth_required(
    api_client: AsyncClient, fixture: Fixture, monkeypatch, path: str
) -> None:
    monkeypatch.setattr(settings, "api_auth_required", True)

    response = await api_client.post(path, json={"content": "item91 anonymous"})

    assert response.status_code == 401, response.text
    assert response.json()["data"]["code"] == "unauthorized"
    assert await _user_messages(fixture.agent_id) == []
