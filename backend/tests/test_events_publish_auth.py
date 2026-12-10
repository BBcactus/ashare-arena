"""`POST /api/v1/events` 的写通道鉴权与 origin 推导（item 86）。

真库 + 真 app：鉴权要回 `principal/apikey/agent` 三张表，origin 要读回真 `event` 行，
内存 Fake 证明不了这两件事。临时数据自建自清，不碰种子数据。

口径（与 `docs/event-catalog.md` / `docs/api-reference.md` 同步）：

- 写通道必须显式凭证：agent apikey（`Authorization: Bearer zt_...`）或 owner key
  （`X-ZT-Key`）；匿名一律 401，**与 `api_auth_required` 无关**；
- `origin` 由服务端按凭证推导：agent → `agent:{id}`，owner → `human:owner:main`；
  请求体里的 `origin` 只用于发现伪造尝试（打 warning），不落库；
- 成功发布在同一事务写 `audit_log`（`action=event.publish`）；401/403 在依赖层拦截，
  不落审计；
- 同 `dedupe_key` 重复发布不新建事件（响应 `deduped=true`、审计 `detail.created=false`），
  响应 `origin` 仍是**本次调用方**的推导值，不回显首次发布者的 origin。
- item 92 起 dedupe_key 按身份命名空间隔离（agent → `agent:{id}:`、服务 → `service:`，
  owner 不变），跨凭证不能互相占用；生产者白名单/限流/severity=0 的用例见
  `tests/test_event_publish_producers_db.py`。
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

OWNER_KEY = "item86-test-owner-key"
OWNER_ORIGIN = "human:owner:main"
DEDUPE_PREFIX = "item86-"


class AgentFixture(NamedTuple):
    agent_id: uuid.UUID
    principal_id: uuid.UUID
    apikey: str


async def _create_agent() -> AgentFixture:
    from app.identity.application.agents import IssueApiKey
    from app.identity.infrastructure.sql_repository import SqlIdentityRepository

    tag = f"{DEDUPE_PREFIX}{uuid.uuid4().hex[:10]}"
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


async def _drop(fixture: AgentFixture) -> None:
    async with session_scope() as session:
        event_ids = "SELECT id FROM event WHERE dedupe_key LIKE :prefix"
        params = {"prefix": f"{DEDUPE_PREFIX}%"}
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
            text(
                "DELETE FROM audit_log WHERE action = 'event.publish' "
                "AND subject_id = :subject_id"
            ),
            {"subject_id": str(fixture.agent_id)},
        )
        await session.execute(
            text("DELETE FROM apikey WHERE principal_id = :pid"),
            {"pid": fixture.principal_id},
        )
        await session.execute(
            text("DELETE FROM agent WHERE id = :aid"), {"aid": fixture.agent_id}
        )
        await session.execute(
            text("DELETE FROM principal WHERE id = :pid"), {"pid": fixture.principal_id}
        )
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def agent(api_client: AsyncClient) -> AsyncIterator[AgentFixture]:
    created = await _create_agent()
    try:
        yield created
    finally:
        await _drop(created)


def _body(
    agent: AgentFixture,
    *,
    origin: str | None,
    type_: str = "agent.self_trigger",
    subject_type: str = "agent",
    subject_id: str | None = None,
) -> dict:
    """默认发 `agent.self_trigger`（agent 白名单内），payload.agent_id 指向临时 agent。

    临时 agent 没有 `wake_policy` 行，发布不会入队；也避开通知白名单，
    测试只留一条 event 事实，teardown 好清。item 92 起 agent 的 dedupe_key 落库时
    带 `agent:{id}:` 前缀（见 `EventPublisher.scoped_dedupe_key`），本文件用
    `_scoped_key` 断言落库键。
    """
    body = {
        "type": type_,
        "subject_type": subject_type,
        "subject_id": subject_id or str(agent.agent_id),
        "payload": {"agent_id": str(agent.agent_id), "reason": "item86 test"},
        "dedupe_key": f"{DEDUPE_PREFIX}{uuid.uuid4().hex}",
        "trace_id": f"{DEDUPE_PREFIX}trace-{uuid.uuid4().hex}",
        "severity": 2,
    }
    if origin is not None:
        body["origin"] = origin
    return body


def _scoped_key(agent: AgentFixture, raw: str) -> str:
    """agent 通道的去重键命名空间（item 92）。"""
    return f"agent:{agent.agent_id}:{raw}"


async def _stored_origin(dedupe_key: str) -> str | None:
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT origin FROM event WHERE dedupe_key = :key"),
                {"key": dedupe_key},
            )
        ).scalar_one_or_none()


async def _audit_rows(trace_id: str) -> list[dict]:
    """按 trace_id 取本用例的发布审计行（trace_id 每个 `_body` 唯一）。"""
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT actor_type, actor_id, action, subject_type, subject_id, "
                    "trace_id, result, detail FROM audit_log "
                    "WHERE action = 'event.publish' AND trace_id = :trace_id"
                ),
                {"trace_id": trace_id},
            )
        ).mappings().all()
    return [dict(row) for row in rows]


def _key_headers(agent: AgentFixture) -> dict[str, str]:
    return {"Authorization": f"Bearer {agent.apikey}"}


# ------------------------------------------------------------------ 匿名一律 401


@pytest.mark.parametrize("auth_required", [False, True])
async def test_anonymous_publish_is_401_regardless_of_api_auth_required(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch, auth_required: bool
) -> None:
    """`api_auth_required` 只管读接口的 dev 回落；写事件两态都必须 401。"""
    monkeypatch.setattr(settings, "api_auth_required", auth_required)
    body = _body(agent, origin="human:owner:main")

    response = await api_client.post("/api/v1/events", json=body)

    assert response.status_code == 401, response.text
    assert response.json()["data"]["code"] == "auth.missing_credential"
    assert await _stored_origin(body["dedupe_key"]) is None
    assert await _audit_rows(body["trace_id"]) == []


async def test_invalid_agent_key_is_401(api_client: AsyncClient, agent: AgentFixture) -> None:
    body = _body(agent, origin=None)

    response = await api_client.post(
        "/api/v1/events",
        json=body,
        headers={"Authorization": "Bearer zt_not-a-real-key"},
    )

    assert response.status_code == 401, response.text
    assert response.json()["data"]["code"] == "auth.invalid_apikey"
    assert await _stored_origin(body["dedupe_key"]) is None
    assert await _audit_rows(body["trace_id"]) == []


# ------------------------------------------------------- agent：origin 服务端推导


async def test_agent_publish_succeeds_with_derived_origin(
    api_client: AsyncClient, agent: AgentFixture
) -> None:
    body = _body(agent, origin=None)

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_key_headers(agent)
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["origin"] == f"agent:{agent.agent_id}"
    assert (
        await _stored_origin(_scoped_key(agent, body["dedupe_key"]))
        == f"agent:{agent.agent_id}"
    )


async def test_successful_publish_writes_audit_row(
    api_client: AsyncClient, agent: AgentFixture
) -> None:
    """写操作必须留审计（`backend/CLAUDE.md` §10）：actor 取凭证、detail 带事件身份。"""
    body = _body(agent, origin=None)

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_key_headers(agent)
    )

    assert response.status_code == 200, response.text
    rows = await _audit_rows(body["trace_id"])
    assert len(rows) == 1
    row = rows[0]
    assert row["actor_type"] == "agent"
    assert row["actor_id"] == str(agent.agent_id)
    assert row["action"] == "event.publish"
    assert row["subject_type"] == "agent"
    assert row["subject_id"] == str(agent.agent_id)
    assert row["trace_id"] == body["trace_id"]
    assert row["result"] == "success"
    assert row["detail"] == {
        "event_id": response.json()["data"]["event_id"],
        "type": "agent.self_trigger",
        "origin": f"agent:{agent.agent_id}",
        "created": True,
    }


async def test_agent_cannot_forge_human_origin(
    api_client: AsyncClient, agent: AgentFixture
) -> None:
    """agent 自报 `human:...` 不得落库；服务端按凭证写成自己的 agent origin。"""
    body = _body(agent, origin="human:owner:main")

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_key_headers(agent)
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["origin"] == f"agent:{agent.agent_id}"
    assert (
        await _stored_origin(_scoped_key(agent, body["dedupe_key"]))
        == f"agent:{agent.agent_id}"
    )


async def test_same_publisher_dedupe_hit_marks_created_false(
    api_client: AsyncClient, agent: AgentFixture
) -> None:
    """同一调用方同 dedupe_key 重复发布：事件不新建，审计 detail.created=false。

    item 92 起 dedupe_key 按身份命名空间隔离（agent → `agent:{id}:` 前缀），
    跨凭证不再互相去重——agent 无法预占 owner 的 `directive:*` 键；这条用例只
    验证同一发布者自己的幂等语义。
    """
    body = _body(agent, origin=None)

    first = await api_client.post(
        "/api/v1/events", json=body, headers=_key_headers(agent)
    )
    assert first.status_code == 200, first.text
    assert first.json()["data"]["deduped"] is False

    second_body = dict(body, trace_id=f"{DEDUPE_PREFIX}trace-{uuid.uuid4().hex}")
    second = await api_client.post(
        "/api/v1/events", json=second_body, headers=_key_headers(agent)
    )

    assert second.status_code == 200, second.text
    data = second.json()["data"]
    assert data["deduped"] is True
    assert data["event_id"] == first.json()["data"]["event_id"]
    assert data["origin"] == f"agent:{agent.agent_id}"
    rows = await _audit_rows(second_body["trace_id"])
    assert len(rows) == 1
    row = rows[0]
    assert row["actor_type"] == "agent"
    assert row["actor_id"] == str(agent.agent_id)
    assert row["detail"]["created"] is False
    assert row["detail"]["event_id"] == data["event_id"]
    assert row["detail"]["origin"] == f"agent:{agent.agent_id}"
    # 事件事实本身不变：落库 origin 仍是首次发布者。
    assert (
        await _stored_origin(_scoped_key(agent, body["dedupe_key"]))
        == f"agent:{agent.agent_id}"
    )


# ------------------------------------------------------------- owner：人工来源


async def test_owner_key_publishes_with_human_origin(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "zt_owner_key", OWNER_KEY)
    body = _body(
        agent,
        origin="agent:forged",
        type_="human.directive",
        subject_type="chat_message",
        subject_id=f"{DEDUPE_PREFIX}msg",
    )

    response = await api_client.post(
        "/api/v1/events", json=body, headers={"X-ZT-Key": OWNER_KEY}
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["origin"] == OWNER_ORIGIN
    assert await _stored_origin(body["dedupe_key"]) == OWNER_ORIGIN
    rows = await _audit_rows(body["trace_id"])
    assert len(rows) == 1
    assert rows[0]["actor_type"] == "owner"
    assert rows[0]["actor_id"] == "owner:main"


async def test_owner_key_not_configured_is_401(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    """未配置 `ZT_OWNER_KEY` 时 owner 通道关闭，不能退化成匿名可写。"""
    monkeypatch.setattr(settings, "zt_owner_key", "")
    body = _body(agent, origin=None)

    response = await api_client.post(
        "/api/v1/events", json=body, headers={"X-ZT-Key": "anything"}
    )

    assert response.status_code == 401, response.text
    assert response.json()["data"]["code"] == "auth.owner_key_unconfigured"
    assert await _stored_origin(body["dedupe_key"]) is None
    assert await _audit_rows(body["trace_id"]) == []


async def test_wrong_owner_key_is_403(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "zt_owner_key", OWNER_KEY)
    body = _body(agent, origin=None)

    response = await api_client.post(
        "/api/v1/events", json=body, headers={"X-ZT-Key": "wrong-key"}
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "auth.owner_key_invalid"
    assert await _stored_origin(body["dedupe_key"]) is None
    assert await _audit_rows(body["trace_id"]) == []
