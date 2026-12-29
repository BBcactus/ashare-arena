"""唤醒队列读/回收通道的凭证边界（item 92，审计 P2-5）。

`GET /wakes` 与 `POST /wakes/reap` 原先没有任何身份依赖：匿名可读所有 agent 的
唤醒队列，匿名可触发回收把正在跑的 run 判超时回队。修法：

- `GET /wakes`：owner key 可查任意 agent；agent apikey / 用户 JWT（含 dev 无凭证
  兜底）只能看自己的队列，显式查别人的 agent_id → 404（不泄露存在性）；
- `POST /wakes/reap`：只接受 owner key 或服务间 token；agent apikey 403、匿名 401。
  60 秒调度与运维手动触发走同一用例，调度器不经 HTTP，不受影响。

真库 + 真 app：唤醒行与身份都要回表。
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

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

OWNER_KEY = "item92-wake-owner-key"
SERVICE_TOKEN = "item92-wake-service-token"
PREFIX = "item92w-"


class AgentFixture(NamedTuple):
    agent_id: uuid.UUID
    principal_id: uuid.UUID
    apikey: str


async def _create_agent() -> AgentFixture:
    from app.identity.application.agents import IssueApiKey
    from app.identity.infrastructure.sql_repository import SqlIdentityRepository

    tag = f"{PREFIX}{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        principal_id = (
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
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, status) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, 'active') RETURNING id"
                ),
                {"pid": principal_id, "name": tag, "ns": f"agent.{tag}"},
            )
        ).scalar_one()
        apikey, _key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name=tag, ttl_days=1
        )
        await session.commit()
    return AgentFixture(agent_id=agent_id, principal_id=principal_id, apikey=apikey)


async def _insert_wake(agent_id: uuid.UUID, *, suffix: str) -> int:
    """一条 queued 唤醒 + 它引用的事件（列表只读表，不需要真实投递链路）。"""
    async with session_scope() as session:
        event_id = (
            await session.execute(
                text(
                    "INSERT INTO event (type, severity, subject_type, subject_id, payload, "
                    "dedupe_key, origin, trace_id, as_of) "
                    "VALUES ('agent.task_assigned', 2, 'agent', :sid, "
                    "'{}'::jsonb, :key, 'agent', :trace, now()) RETURNING id"
                ),
                {
                    "sid": str(agent_id),
                    "key": f"{PREFIX}{suffix}-{uuid.uuid4().hex}",
                    "trace": f"{PREFIX}trace-{uuid.uuid4().hex}",
                },
            )
        ).scalar_one()
        wake_id = (
            await session.execute(
                text(
                    "INSERT INTO wake_queue (agent_id, event_id, priority, status) "
                    "VALUES (:aid, :eid, 2, 'queued') RETURNING id"
                ),
                {"aid": agent_id, "eid": event_id},
            )
        ).scalar_one()
        await session.commit()
    return int(wake_id)


async def _drop(agents: list[AgentFixture]) -> None:
    async with session_scope() as session:
        for agent in agents:
            await session.execute(
                text("DELETE FROM wake_queue WHERE agent_id = :aid"),
                {"aid": agent.agent_id},
            )
            await session.execute(
                text("DELETE FROM subscription_skip WHERE agent_id = :aid"),
                {"aid": agent.agent_id},
            )
            await session.execute(
                text("DELETE FROM event WHERE dedupe_key LIKE :prefix"),
                {"prefix": f"%{PREFIX}%"},
            )
            await session.execute(
                text("DELETE FROM apikey WHERE principal_id = :pid"),
                {"pid": agent.principal_id},
            )
            await session.execute(
                text("DELETE FROM agent WHERE id = :aid"), {"aid": agent.agent_id}
            )
            await session.execute(
                text("DELETE FROM principal WHERE id = :pid"),
                {"pid": agent.principal_id},
            )
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def agents(api_client: AsyncClient) -> AsyncIterator[tuple[AgentFixture, AgentFixture]]:
    first = await _create_agent()
    second = await _create_agent()
    try:
        yield first, second
    finally:
        await _drop([first, second])


def _key_headers(agent: AgentFixture) -> dict[str, str]:
    return {"Authorization": f"Bearer {agent.apikey}"}


async def test_anonymous_cannot_list_wakes_in_strict_mode(
    api_client: AsyncClient, agents, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "api_auth_required", True)

    response = await api_client.get("/api/v1/wakes")

    assert response.status_code == 401, response.text


async def test_agent_only_sees_own_wakes(
    api_client: AsyncClient, agents, monkeypatch
) -> None:
    first, second = agents
    own_wake = await _insert_wake(first.agent_id, suffix="own")
    await _insert_wake(second.agent_id, suffix="other")
    monkeypatch.setattr(settings, "api_auth_required", True)

    response = await api_client.get(
        "/api/v1/wakes", params={"limit": 200}, headers=_key_headers(first)
    )

    assert response.status_code == 200, response.text
    ids = [item["id"] for item in response.json()["data"]["items"]]
    assert own_wake in ids
    assert all(item["agent_id"] == str(first.agent_id) for item in response.json()["data"]["items"])


async def test_agent_cannot_query_another_agents_queue(
    api_client: AsyncClient, agents, monkeypatch
) -> None:
    first, second = agents
    await _insert_wake(second.agent_id, suffix="secret")
    monkeypatch.setattr(settings, "api_auth_required", True)

    response = await api_client.get(
        "/api/v1/wakes",
        params={"agent_id": str(second.agent_id)},
        headers=_key_headers(first),
    )

    assert response.status_code == 404, response.text
    assert response.json()["data"]["code"] == "agent.not_found"


async def test_owner_key_can_list_any_agents_wakes(
    api_client: AsyncClient, agents, monkeypatch
) -> None:
    _first, second = agents
    second_wake = await _insert_wake(second.agent_id, suffix="owner-view")
    monkeypatch.setattr(settings, "zt_owner_key", OWNER_KEY)

    response = await api_client.get(
        "/api/v1/wakes",
        params={"agent_id": str(second.agent_id), "limit": 200},
        headers={"X-ZT-Key": OWNER_KEY},
    )

    assert response.status_code == 200, response.text
    ids = [item["id"] for item in response.json()["data"]["items"]]
    assert second_wake in ids


async def test_anonymous_cannot_reap_in_strict_mode(
    api_client: AsyncClient, agents, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "api_auth_required", True)
    monkeypatch.setattr(settings, "arena_service_token", SERVICE_TOKEN)

    response = await api_client.post("/api/v1/wakes/reap")

    assert response.status_code == 401, response.text
    assert response.json()["data"]["code"] == "auth.missing_credential"


async def test_agent_apikey_cannot_reap(
    api_client: AsyncClient, agents, monkeypatch
) -> None:
    first, _second = agents
    monkeypatch.setattr(settings, "api_auth_required", True)

    response = await api_client.post(
        "/api/v1/wakes/reap", headers=_key_headers(first)
    )

    assert response.status_code == 403, response.text


async def test_service_token_can_reap(
    api_client: AsyncClient, agents, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "arena_service_token", SERVICE_TOKEN)

    response = await api_client.post(
        "/api/v1/wakes/reap", headers={"X-Arena-Service-Token": SERVICE_TOKEN}
    )

    assert response.status_code == 200, response.text
    assert set(response.json()["data"]) >= {"reaped", "requeued", "orphans", "runs", "wakes"}


async def test_owner_key_can_reap(
    api_client: AsyncClient, agents, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "zt_owner_key", OWNER_KEY)

    response = await api_client.post(
        "/api/v1/wakes/reap", headers={"X-ZT-Key": OWNER_KEY}
    )

    assert response.status_code == 200, response.text
