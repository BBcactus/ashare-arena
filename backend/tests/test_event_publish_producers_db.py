"""事件写通道的生产者边界（item 92，审计 P0-1 / P1-2 / P1-3 / P2-6）。

承接 item 86（`tests/test_events_publish_auth.py`：写通道必须显式凭证、origin 由
凭证推导），本文件补齐「凭证 → 允许发布什么」这一层：

- **producer → 事件类型白名单**：agent 只能发 `agent.*` 里 `EVENT_ORIGINS` 标为
  agent 产生的类型；owner key 只能发 `human.*`；服务间 token 只能发目录标为
  rule/scheduler/trading/system 产生的内部类型，且 origin 必须与目录一致。
  agent 拿 apikey 发 `human.directive` / `system.kill_switch` 会让接收方按 owner
  语气渲染或触发 P0 行为（审计 P1-2）。
- **dedupe 命名空间隔离**：agent 的 dedupe_key 落库时加 `agent:{id}:` 前缀、
  服务 token 加 `service:` 前缀，owner 不前缀。否则 agent 先发一条
  `dedupe_key=directive:{message.id}` 就能把 owner 的真实指令静默去重（审计 P0-1
  派生项）。
- **发布层配额**：`agent.self_trigger` 每日 3 条的限制在 `PublishEvent` 里生效，
  走通用 `/events` 不能绕过；agent 不能自报 `severity=0` 绕开唤醒预算。
- **服务间 token**：新配置项 `ARENA_SERVICE_TOKEN`，未配置时服务通道关闭。

真库 + 真 app：apikey 认证要回三张身份表、事件与审计要读回真行，内存 Fake 证明不了。
临时数据自建自清，不碰种子数据。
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

OWNER_KEY = "item92-owner-key"
SERVICE_TOKEN = "item92-service-token"
PREFIX = "item92p-"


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


async def _drop(agents: list[AgentFixture]) -> None:
    params = {
        "prefix": f"%{PREFIX}%",
        "trace_prefix": f"{PREFIX}%",
        "aids": [agent.agent_id for agent in agents],
        "pids": [agent.principal_id for agent in agents],
    }
    async with session_scope() as session:
        event_ids = "SELECT id FROM event WHERE dedupe_key LIKE :prefix"
        await session.execute(
            text(f"DELETE FROM subscription_skip WHERE event_id IN ({event_ids})"), params
        )
        await session.execute(
            text(f"DELETE FROM wake_queue WHERE event_id IN ({event_ids})"), params
        )
        await session.execute(
            text("DELETE FROM event WHERE dedupe_key LIKE :prefix"), params
        )
        await session.execute(
            text("DELETE FROM audit_log WHERE trace_id LIKE :trace_prefix"), params
        )
        await session.execute(
            text("DELETE FROM apikey WHERE principal_id = ANY(:pids)"), params
        )
        await session.execute(text("DELETE FROM agent WHERE id = ANY(:aids)"), params)
        await session.execute(
            text("DELETE FROM principal WHERE id = ANY(:pids)"), params
        )
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def agent(api_client: AsyncClient) -> AsyncIterator[AgentFixture]:
    created = await _create_agent()
    try:
        yield created
    finally:
        await _drop([created])


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def second_agent(api_client: AsyncClient) -> AsyncIterator[AgentFixture]:
    created = await _create_agent()
    try:
        yield created
    finally:
        await _drop([created])


def _key_headers(agent: AgentFixture) -> dict[str, str]:
    return {"Authorization": f"Bearer {agent.apikey}"}


def _owner_headers() -> dict[str, str]:
    return {"X-ZT-Key": OWNER_KEY}


def _service_headers(token: str = SERVICE_TOKEN) -> dict[str, str]:
    return {"X-Arena-Service-Token": token}


def _body(
    *,
    type_: str,
    agent_id: uuid.UUID,
    origin: str | None = None,
    severity: int | None = None,
    dedupe_key: str | None = None,
    subject_type: str = "agent",
    subject_id: str | None = None,
) -> dict:
    body = {
        "type": type_,
        "subject_type": subject_type,
        "subject_id": subject_id or str(agent_id),
        "payload": {"agent_id": str(agent_id)},
        "dedupe_key": dedupe_key or f"{PREFIX}{uuid.uuid4().hex}",
        "trace_id": f"{PREFIX}trace-{uuid.uuid4().hex}",
    }
    if origin is not None:
        body["origin"] = origin
    if severity is not None:
        body["severity"] = severity
    return body


async def _stored_origin(dedupe_key: str) -> str | None:
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT origin FROM event WHERE dedupe_key = :key"),
                {"key": dedupe_key},
            )
        ).scalar_one_or_none()


async def _count_events(dedupe_key: str) -> int:
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    text("SELECT count(*) FROM event WHERE dedupe_key = :key"),
                    {"key": dedupe_key},
                )
            ).scalar_one()
        )


# ------------------------------------------------------- producer → 类型白名单


@pytest.mark.parametrize(
    "event_type",
    ["human.directive", "system.kill_switch", "market.limit_up", "contest.joined"],
)
async def test_agent_cannot_publish_non_agent_types(
    api_client: AsyncClient, agent: AgentFixture, event_type: str
) -> None:
    """agent apikey 只能发目录里标为 agent 产生的 `agent.*`（审计 P1-2）。"""
    body = _body(type_=event_type, agent_id=agent.agent_id)

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_key_headers(agent)
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "event.type_forbidden"
    assert await _count_events(body["dedupe_key"]) == 0


async def test_unregistered_type_is_422(
    api_client: AsyncClient, agent: AgentFixture
) -> None:
    """未注册类型先报 422（目录层），与白名单的 403 分开。"""
    body = _body(type_="agent.not_registered_yet", agent_id=agent.agent_id)

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_key_headers(agent)
    )

    assert response.status_code == 422, response.text
    assert response.json()["data"]["code"] == "invalid_argument"
    assert await _count_events(body["dedupe_key"]) == 0


async def test_agent_can_publish_agent_task_status(
    api_client: AsyncClient, agent: AgentFixture
) -> None:
    body = _body(type_="agent.task_status", agent_id=agent.agent_id)

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_key_headers(agent)
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["origin"] == f"agent:{agent.agent_id}"


async def test_owner_key_publishes_human_directive(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "zt_owner_key", OWNER_KEY)
    body = _body(
        type_="human.directive",
        agent_id=agent.agent_id,
        subject_type="chat_message",
        subject_id=f"{PREFIX}msg",
    )

    response = await api_client.post("/api/v1/events", json=body, headers=_owner_headers())

    assert response.status_code == 200, response.text
    assert response.json()["data"]["origin"] == "human:owner:main"
    assert await _stored_origin(body["dedupe_key"]) == "human:owner:main"


@pytest.mark.parametrize("event_type", ["agent.self_trigger", "system.kill_switch"])
async def test_owner_key_cannot_publish_non_human_types(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch, event_type: str
) -> None:
    """owner key 的写通道只发 `human.*`；kill switch 有专用用例，不能靠发事件冒充。"""
    monkeypatch.setattr(settings, "zt_owner_key", OWNER_KEY)
    body = _body(type_=event_type, agent_id=agent.agent_id)

    response = await api_client.post("/api/v1/events", json=body, headers=_owner_headers())

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "event.type_forbidden"
    assert await _count_events(body["dedupe_key"]) == 0


# ------------------------------------------------------------ 服务间 token


async def test_service_token_unconfigured_is_401(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "arena_service_token", "")
    body = _body(type_="market.limit_up", agent_id=agent.agent_id, subject_type="stock", subject_id="600000", origin="rule")

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_service_headers()
    )

    assert response.status_code == 401, response.text
    assert response.json()["data"]["code"] == "auth.service_token_unconfigured"
    assert await _count_events(body["dedupe_key"]) == 0


async def test_service_token_wrong_is_403(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "arena_service_token", SERVICE_TOKEN)
    body = _body(type_="market.limit_up", agent_id=agent.agent_id, subject_type="stock", subject_id="600000", origin="rule")

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_service_headers("wrong-token")
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "auth.service_token_invalid"
    assert await _count_events(body["dedupe_key"]) == 0


async def test_service_token_publishes_internal_event(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "arena_service_token", SERVICE_TOKEN)
    body = _body(
        type_="market.limit_up",
        agent_id=agent.agent_id,
        subject_type="stock",
        subject_id="600000",
        origin="rule",
    )

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_service_headers()
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["origin"] == "rule"
    assert await _stored_origin(f"service:{body['dedupe_key']}") == "rule"


async def test_service_origin_must_match_event_type(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    """origin 与目录里的事件生产者不一致 → 403（`market.limit_up` 是 rule 产出）。"""
    monkeypatch.setattr(settings, "arena_service_token", SERVICE_TOKEN)
    body = _body(
        type_="market.limit_up",
        agent_id=agent.agent_id,
        subject_type="stock",
        subject_id="600000",
        origin="scheduler",
    )

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_service_headers()
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "event.origin_forbidden"
    assert await _count_events(body["dedupe_key"]) == 0


@pytest.mark.parametrize("event_type", ["human.directive", "agent.self_trigger", "system.kill_switch"])
async def test_service_token_cannot_publish_human_or_agent_types(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch, event_type: str
) -> None:
    monkeypatch.setattr(settings, "arena_service_token", SERVICE_TOKEN)
    body = _body(type_=event_type, agent_id=agent.agent_id, origin="system")

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_service_headers()
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "event.type_forbidden"
    assert await _count_events(body["dedupe_key"]) == 0


async def test_service_origin_defaults_to_system(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    """不传 origin 时按服务身份落 `system`（目录里 `budget.exceeded` 是 system 产出）。"""
    monkeypatch.setattr(settings, "arena_service_token", SERVICE_TOKEN)
    body = _body(type_="budget.exceeded", agent_id=agent.agent_id)

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_service_headers()
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["origin"] == "system"
    assert await _stored_origin(f"service:{body['dedupe_key']}") == "system"


# ------------------------------------------------------- severity=0 仅内部/owner


async def test_agent_cannot_self_assign_severity_zero(
    api_client: AsyncClient, agent: AgentFixture
) -> None:
    """`severity=0` 会跳过唤醒预算/静默/冷却三闸（审计 P2-6），agent 不能自报。"""
    body = _body(
        type_="agent.self_trigger", agent_id=agent.agent_id, severity=0
    )

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_key_headers(agent)
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "event.severity_forbidden"
    assert await _count_events(body["dedupe_key"]) == 0


async def test_service_may_set_severity_zero(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "arena_service_token", SERVICE_TOKEN)
    body = _body(
        type_="market.limit_up",
        agent_id=agent.agent_id,
        subject_type="stock",
        subject_id="600000",
        origin="rule",
        severity=0,
    )

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_service_headers()
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["severity"] == 0


# ----------------------------------------------------------- dedupe 命名空间


async def test_agent_dedupe_key_is_namespaced(
    api_client: AsyncClient, agent: AgentFixture
) -> None:
    raw = f"directive:{PREFIX}{uuid.uuid4().hex}"
    body = _body(type_="agent.self_trigger", agent_id=agent.agent_id, dedupe_key=raw)

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_key_headers(agent)
    )

    assert response.status_code == 200, response.text
    scoped = f"agent:{agent.agent_id}:{raw}"
    assert response.json()["data"]["dedupe_key"] == scoped
    assert await _stored_origin(scoped) == f"agent:{agent.agent_id}"
    assert await _count_events(raw) == 0


async def test_agent_cannot_preempt_owner_directive_dedupe_key(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    """审计 P0-1 派生：agent 先占 `directive:*` 不得压掉 owner 的真实指令。"""
    monkeypatch.setattr(settings, "zt_owner_key", OWNER_KEY)
    shared_raw = f"directive:{PREFIX}{uuid.uuid4().hex}"

    agent_body = _body(
        type_="agent.self_trigger", agent_id=agent.agent_id, dedupe_key=shared_raw
    )
    agent_response = await api_client.post(
        "/api/v1/events", json=agent_body, headers=_key_headers(agent)
    )
    assert agent_response.status_code == 200, agent_response.text
    assert agent_response.json()["data"]["deduped"] is False

    owner_body = _body(
        type_="human.directive",
        agent_id=agent.agent_id,
        subject_type="chat_message",
        subject_id=f"{PREFIX}msg",
        dedupe_key=shared_raw,
    )
    owner_response = await api_client.post(
        "/api/v1/events", json=owner_body, headers=_owner_headers()
    )

    assert owner_response.status_code == 200, owner_response.text
    assert owner_response.json()["data"]["deduped"] is False
    assert await _stored_origin(shared_raw) == "human:owner:main"
    assert (
        await _stored_origin(f"agent:{agent.agent_id}:{shared_raw}")
        == f"agent:{agent.agent_id}"
    )


async def test_two_agents_do_not_share_dedupe_namespace(
    api_client: AsyncClient,
    agent: AgentFixture,
    second_agent: AgentFixture,
) -> None:
    """跨身份不能互相占用 dedupe_key：A 发过，B 的同名 key 仍能落库。"""
    raw = f"{PREFIX}{uuid.uuid4().hex}"

    first = await api_client.post(
        "/api/v1/events",
        json=_body(type_="agent.self_trigger", agent_id=agent.agent_id, dedupe_key=raw),
        headers=_key_headers(agent),
    )
    second = await api_client.post(
        "/api/v1/events",
        json=_body(
            type_="agent.self_trigger", agent_id=second_agent.agent_id, dedupe_key=raw
        ),
        headers=_key_headers(second_agent),
    )

    assert first.status_code == 200 and first.json()["data"]["deduped"] is False
    assert second.status_code == 200 and second.json()["data"]["deduped"] is False
    assert await _stored_origin(f"agent:{agent.agent_id}:{raw}") == f"agent:{agent.agent_id}"
    assert (
        await _stored_origin(f"agent:{second_agent.agent_id}:{raw}")
        == f"agent:{second_agent.agent_id}"
    )


async def test_service_dedupe_key_is_namespaced(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "arena_service_token", SERVICE_TOKEN)
    raw = f"{PREFIX}{uuid.uuid4().hex}"
    body = _body(
        type_="market.limit_up",
        agent_id=agent.agent_id,
        subject_type="stock",
        subject_id="600000",
        origin="rule",
        dedupe_key=raw,
    )

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_service_headers()
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["dedupe_key"] == f"service:{raw}"
    assert await _stored_origin(f"service:{raw}") == "rule"


# --------------------------------------------------------------- 发布层配额


async def test_self_trigger_quota_enforced_on_generic_events_endpoint(
    api_client: AsyncClient, agent: AgentFixture
) -> None:
    """每日 3 条自建触发是发布层限制：换端点（通用 `/events`）不能绕过。"""
    responses = [
        await api_client.post(
            "/api/v1/events",
            json=_body(type_="agent.self_trigger", agent_id=agent.agent_id),
            headers=_key_headers(agent),
        )
        for _ in range(3)
    ]
    assert [r.status_code for r in responses] == [200, 200, 200]

    fourth_body = _body(type_="agent.self_trigger", agent_id=agent.agent_id)
    fourth = await api_client.post(
        "/api/v1/events", json=fourth_body, headers=_key_headers(agent)
    )

    assert fourth.status_code == 429, fourth.text
    assert fourth.json()["data"]["code"] == "rate_limited"
    assert await _count_events(fourth_body["dedupe_key"]) == 0


async def test_agent_publish_is_rate_limited(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    """来源限流：同一 origin 每分钟最多 N 条（复用 event 表的 count_events）。"""
    monkeypatch.setattr(settings, "agent_event_publish_rate_per_min", 2)
    statuses = []
    for _ in range(3):
        response = await api_client.post(
            "/api/v1/events",
            json=_body(type_="agent.task_status", agent_id=agent.agent_id),
            headers=_key_headers(agent),
        )
        statuses.append(response.status_code)
        last = response

    assert statuses == [200, 200, 429], last.text
    assert last.json()["data"]["code"] == "rate_limited"
