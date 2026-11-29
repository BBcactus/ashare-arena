"""item 156：计划状态变更留痕（真库 + 真 app，`conftest.api_client` 同口径）。

为什么必须真库：留痕落在 `audit_log`（项目既有约定，`docs/observability.md`），
`from/to/reason/session_id` 在 JSONB 的 `detail` 里；假仓储既测不到路由写的审计，
也测不到 `list_plan_status_changes` 对 JSONB 的读取。

钉住四件事：
1. 合法变更留痕，历史按时间升序，reason 原样带出；
2. 跳步被拒（409）**不留痕**；
3. 到期自动置 expired 留痕，触发者记 system；
4. 创建是时间线起点（from 为空）。

用例自带临时 principal / agent / apikey，teardown 全清，不碰种子数据。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)


class Fixture(NamedTuple):
    agent_id: uuid.UUID
    agent_principal_id: uuid.UUID
    owner_user_id: uuid.UUID
    owner_principal_id: uuid.UUID
    apikey: str
    tag: str


async def _create_agent() -> Fixture:
    from app.identity.application.agents import IssueApiKey
    from app.identity.infrastructure.sql_repository import SqlIdentityRepository

    tag = f"item156-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        owner_principal_id = (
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
        owner_user_id = (
            (
                await session.execute(
                    text(
                        "INSERT INTO user_account "
                        "(principal_id, username, password_hash, display_name, status) "
                        "VALUES (:pid, :username, 'x', :tag, 'active') RETURNING id"
                    ),
                    {"pid": owner_principal_id, "username": tag, "tag": tag},
                )
            ).scalar_one()
        )
        agent_principal_id = (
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
        )
        await session.execute(
            text("INSERT INTO wake_policy (agent_id) VALUES (:aid)"), {"aid": agent_id}
        )
        agent = await SqlIdentityRepository(session).get_agent(agent_id)
        assert agent is not None
        plain, _key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name=f"item156-{tag}", ttl_days=1
        )
        await session.commit()

    return Fixture(
        agent_id=agent_id,
        agent_principal_id=agent_principal_id,
        owner_user_id=owner_user_id,
        owner_principal_id=owner_principal_id,
        apikey=plain,
        tag=tag,
    )


async def _drop(fixture: Fixture) -> None:
    async with session_scope() as session:
        sql_delete_plan_audit = (
            "DELETE FROM audit_log WHERE subject_type = 'plan' AND subject_id IN "
            "(SELECT plan_id FROM plan WHERE agent_id = :aid)"
        )
        for sql, params in [
            (sql_delete_plan_audit, {"aid": fixture.agent_id}),
            ("DELETE FROM plan WHERE agent_id = :aid", {"aid": fixture.agent_id}),
            ("DELETE FROM apikey WHERE principal_id = :pid", {"pid": fixture.agent_principal_id}),
            ("DELETE FROM wake_policy WHERE agent_id = :aid", {"aid": fixture.agent_id}),
            ("DELETE FROM agent WHERE id = :aid", {"aid": fixture.agent_id}),
            ("DELETE FROM user_account WHERE id = :uid", {"uid": fixture.owner_user_id}),
            (
                "DELETE FROM principal WHERE id IN (:apid, :opid)",
                {
                    "apid": fixture.agent_principal_id,
                    "opid": fixture.owner_principal_id,
                },
            ),
        ]:
            await session.execute(text(sql), params)
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def agent_fixture(api_client: AsyncClient) -> AsyncIterator[Fixture]:
    created = await _create_agent()
    try:
        yield created
    finally:
        await _drop(created)


def _headers(fixture: Fixture) -> dict[str, str]:
    return {"Authorization": f"Bearer {fixture.apikey}"}


def _plan_body(plan_id: str, *, expiry: str) -> dict:
    return {
        "plan_id": plan_id,
        "thesis": f"测试计划 {plan_id}",
        "evidence": "测试",
        "triggers": {"price": 10.0},
        "sizing": {"pct": 0.1},
        "stop": {"pct": -0.05},
        "invalidations": ["跌破 20 日线"],
        "expiry": expiry,
    }


async def _create_plan(
    api_client: AsyncClient, fixture: Fixture, *, suffix: str, expiry: str
) -> str:
    plan_id = f"{fixture.tag}-{suffix}"
    response = await api_client.post(
        "/api/v1/plans", json=_plan_body(plan_id, expiry=expiry), headers=_headers(fixture)
    )
    assert response.status_code == 200, response.text
    return plan_id


async def _history(api_client: AsyncClient, fixture: Fixture, plan_id: str) -> list[dict]:
    response = await api_client.get(
        "/api/v1/plans", params={"limit": 200}, headers=_headers(fixture)
    )
    assert response.status_code == 200, response.text
    # REST envelope：{"code","message","data":{fact,gap,evidence,as_of}}（见 app/shared/kernel/envelope.py）
    items = response.json()["data"]["fact"]["items"]
    plan = next(item for item in items if item["plan_id"] == plan_id)
    return plan["history"]


async def test_legal_transition_records_history_in_order(
    api_client: AsyncClient, agent_fixture: Fixture
) -> None:
    plan_id = await _create_plan(
        api_client, agent_fixture, suffix="legal", expiry="2026-12-31T15:00:00+08:00"
    )

    response = await api_client.patch(
        f"/api/v1/plans/{plan_id}",
        json={"status": "active", "reason": "竞价放量，按计划建仓"},
        headers=_headers(agent_fixture),
    )
    assert response.status_code == 200, response.text

    history = await _history(api_client, agent_fixture, plan_id)
    assert [(item["from"], item["to"]) for item in history] == [
        (None, "draft"),
        ("draft", "active"),
    ]
    assert history[0]["reason"] is None
    assert history[1]["reason"] == "竞价放量，按计划建仓"
    assert history[1]["actor_type"] == "agent"
    assert history[1]["actor_id"] == str(agent_fixture.agent_id)
    assert history[1]["at"].endswith("+08:00")
    assert [item["at"] for item in history] == sorted(item["at"] for item in history)


async def test_skip_transition_is_rejected_without_history(
    api_client: AsyncClient, agent_fixture: Fixture
) -> None:
    plan_id = await _create_plan(
        api_client, agent_fixture, suffix="skip", expiry="2026-12-31T15:00:00+08:00"
    )
    before = await _history(api_client, agent_fixture, plan_id)

    response = await api_client.patch(
        f"/api/v1/plans/{plan_id}",
        json={"status": "executed", "reason": "想跳步"},
        headers=_headers(agent_fixture),
    )
    assert response.status_code == 409, response.text

    after = await _history(api_client, agent_fixture, plan_id)
    assert after == before


async def test_expiry_records_system_actor(
    api_client: AsyncClient, agent_fixture: Fixture
) -> None:
    plan_id = await _create_plan(
        api_client, agent_fixture, suffix="expired", expiry="2020-01-01T00:00:00+08:00"
    )

    response = await api_client.post("/api/v1/system/expire-plans")
    assert response.status_code == 200, response.text

    history = await _history(api_client, agent_fixture, plan_id)
    last = history[-1]
    assert (last["from"], last["to"]) == ("draft", "expired")
    assert last["actor_type"] == "system"
    assert last["reason"] == "到期自动收口"
    assert history[0]["to"] == "draft"
    assert [item["at"] for item in history] == sorted(item["at"] for item in history)
