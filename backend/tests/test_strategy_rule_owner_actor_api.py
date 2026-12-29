"""item 642 S4 复核：用户端用户 JWT（无 `X-Arena-Agent`）在策略规则 REST 上按 owner 处理。

覆盖（设计 §9.3 / §15）：
- 名下有 active agent 的用户 JWT 且不带 `X-Arena-Agent` → owner：
  - 创建规则 `created_by_type=owner`、`created_by_actor_id=user:<user_id>`；
  - 可为自己名下「另一个 agent」绑定的账户创建/管理规则（自动解析到账户绑定 agent）；
  - 列表/详情跨自己名下所有账户；
- 显式 `X-Arena-Agent` 或 agent apikey 仍按 agent：只见自己 agent 的规则、跨账户 404/403、
  创建的规则 `created_by_type=agent`；
- admin 仍只读（创建 403 `strategy.admin_readonly`、resume 403）且可紧急退役
  （`strategy.admin_readonly` 之外的既有紧急操作不受影响）。
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import NamedTuple

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.identity.application.agents import IssueApiKey
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope
from app.trading.infrastructure.models import AgentAccountBinding, CapitalAccount
from tests import test_strategy_rule_control_api as _control_api
from tests.test_strategy_rule_control_api import Env
from tests.test_strategy_rules_db import _valid_spec

# 复用 control_api 的 `env` fixture（经模块属性转出，避免同名 import 被 F811 判重定义）。
env = _control_api.env

pytestmark = pytest.mark.asyncio(loop_scope="session")


class SecondAgent(NamedTuple):
    tag: str
    agent_id: uuid.UUID
    agent_principal_id: uuid.UUID
    apikey: str
    account_id: uuid.UUID
    playbook_key: str
    budget_id: int


async def _seed_second_agent(api_client: AsyncClient, tenant: Env) -> SecondAgent:
    """同一用户名下再造一个 agent + 绑定账户 + 打法 + 试验预算（非默认 agent）。"""
    o = tenant.o
    tag = f"{o.tag}-b"
    account_id = uuid.uuid4()
    playbook_key = f"pb_{tag.replace('-', '_')}"
    async with session_scope() as session:
        user_principal_id = (
            await session.execute(
                text("SELECT principal_id FROM user_account WHERE id = :uid"),
                {"uid": o.user_id},
            )
        ).scalar_one()
        agent_principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) VALUES ('agent', :tag) "
                    "RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                    "owner_user_id, status) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, :owner, 'active') RETURNING id"
                ),
                {
                    "pid": agent_principal_id,
                    "name": tag,
                    "ns": f"agent.{tag}",
                    "owner": o.user_id,
                },
            )
        ).scalar_one()
        await session.execute(
            text("INSERT INTO wake_policy (agent_id) VALUES (:aid)"), {"aid": agent_id}
        )
        agent = await SqlIdentityRepository(session).get_agent(agent_id)
        assert agent is not None
        plain, _key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name=tag, ttl_days=1
        )
        session.add(
            CapitalAccount(
                id=account_id,
                principal_id=user_principal_id,
                name=f"账户-{tag}",
                source="personal",
                cash=Decimal("100000.00"),
                frozen_cash=Decimal("0.00"),
                withdrawable_cash=Decimal("100000.00"),
                owner_agent_id=agent_id,
            )
        )
        await session.flush()
        session.add(
            AgentAccountBinding(
                agent_id=agent_id,
                account_id=account_id,
                owner_user_id=o.user_id,
                is_default=False,
                source="test",
                created_by="test",
            )
        )
    headers = {"Authorization": f"Bearer {plain}"}
    pb = await api_client.post(
        "/api/v1/strategy/playbooks",
        headers=headers,
        json={
            "key": playbook_key,
            "name": "第二 agent 打法",
            "template": {"mode": "daban", "sizing_pct": 20, "stop_loss_pct": -5},
        },
    )
    assert pb.status_code == 200, pb.text
    budget = await api_client.post(
        "/api/v1/strategy/trial-budgets",
        headers=headers,
        json={
            "account_id": str(account_id),
            "playbook_key": playbook_key,
            "name": "第二 agent 预算",
            "playbook_version": 1,
            "max_loss_per_trade": 200,
            "max_cumulative_loss": 500,
            "max_trades_total": 10,
            "max_trades_per_day": 2,
            "idempotency_key": f"idem-{tag}",
        },
    )
    assert budget.status_code == 200, budget.text
    return SecondAgent(
        tag=tag,
        agent_id=agent_id,
        agent_principal_id=agent_principal_id,
        apikey=plain,
        account_id=account_id,
        playbook_key=playbook_key,
        budget_id=budget.json()["data"]["fact"]["budget"]["id"],
    )


async def _cleanup_second_agent(second: SecondAgent) -> None:
    """只清理第二个 agent 的资源（保留原租户 user/principal，交给 env fixture 收尾）。"""
    aid = second.account_id
    async with session_scope() as session:
        await session.execute(
            text(
                "DELETE FROM audit_log WHERE subject_type IN "
                "('strategy_rule','strategy_rule_version','strategy_account_switch') "
                "AND (detail->>'account_id' = :aid_str OR detail->>'rule_id' IN "
                "(SELECT id::text FROM strategy_rule WHERE account_id = :aid))"
            ),
            {"aid": aid, "aid_str": str(aid)},
        )
        await session.execute(
            text("DELETE FROM strategy_account_switch WHERE account_id = :aid"), {"aid": aid}
        )
        await session.execute(text("DELETE FROM strategy_rule WHERE account_id = :aid"), {"aid": aid})
        await session.execute(
            text(
                "DELETE FROM audit_log WHERE subject_type = 'trial_budget' AND subject_id IN "
                "(SELECT id::text FROM trial_budget WHERE account_id = :aid)"
            ),
            {"aid": aid},
        )
        await session.execute(
            text(
                "DELETE FROM trial_budget_event WHERE budget_id IN "
                "(SELECT id FROM trial_budget WHERE account_id = :aid)"
            ),
            {"aid": aid},
        )
        await session.execute(text("DELETE FROM trial_budget WHERE account_id = :aid"), {"aid": aid})
        await session.execute(
            text("DELETE FROM audit_log WHERE subject_type = 'playbook' AND subject_id = :key"),
            {"key": second.playbook_key},
        )
        await session.execute(
            text("DELETE FROM playbook_version WHERE playbook_key = :key"),
            {"key": second.playbook_key},
        )
        await session.execute(
            text("DELETE FROM playbook WHERE key = :key"), {"key": second.playbook_key}
        )
        await session.execute(
            text("DELETE FROM agent_account_binding WHERE account_id = :aid"), {"aid": aid}
        )
        await session.execute(text("DELETE FROM capital_account WHERE id = :aid"), {"aid": aid})
        await session.execute(
            text("DELETE FROM apikey WHERE principal_id = :pid"),
            {"pid": second.agent_principal_id},
        )
        await session.execute(
            text("DELETE FROM wake_policy WHERE agent_id = :aid"), {"aid": second.agent_id}
        )
        await session.execute(
            text("DELETE FROM agent WHERE id = :aid"), {"aid": second.agent_id}
        )
        await session.execute(
            text("DELETE FROM principal WHERE id = :pid"),
            {"pid": second.agent_principal_id},
        )


async def _create_rule(
    api_client: AsyncClient,
    headers: dict[str, str],
    *,
    account_id: uuid.UUID,
    name: str,
    rule_key: str,
    spec: dict[str, object],
) -> tuple[int, int]:
    resp = await api_client.post(
        "/api/v1/strategy/rules",
        headers=headers,
        json={
            "account_id": str(account_id),
            "name": name,
            "rule_key": rule_key,
            "spec": spec,
        },
    )
    assert resp.status_code == 200, resp.text
    fact = resp.json()["data"]["fact"]
    return fact["rule"]["id"], fact["version"]["version"]


async def test_user_jwt_without_agent_header_is_owner_across_rule_routes(
    env: Env, api_client: AsyncClient
) -> None:
    """用户 JWT 无 `X-Arena-Agent` → owner；显式 header / apikey 仍 agent；admin 仍只读+紧急操作。"""
    tenant = env.o  # 名下有 active agent
    owner = env.o_user_headers  # 纯用户 JWT，无 X-Arena-Agent
    second = await _seed_second_agent(api_client, env)
    try:
        spec1 = _valid_spec(budget_id=tenant.budget_id, playbook_key=tenant.playbook_key)
        spec2 = _valid_spec(budget_id=second.budget_id, playbook_key=second.playbook_key)

        # 1) owner 身份在默认账户创建：created_by_type=owner
        r1, v1 = await _create_rule(
            api_client,
            owner,
            account_id=tenant.account_id,
            name="owner 默认账户规则",
            rule_key=f"own1_{tenant.tag.replace('-', '_')}",
            spec=spec1,
        )
        detail1 = await api_client.get(f"/api/v1/strategy/rules/{r1}", headers=owner)
        assert detail1.status_code == 200, detail1.text
        rule1 = detail1.json()["data"]["fact"]["rule"]
        assert rule1["created_by_type"] == "owner"
        assert rule1["created_by_actor_id"] == f"user:{tenant.user_id}"
        assert rule1["user_id"] == str(tenant.user_id)
        assert rule1["agent_id"] == str(tenant.agent_id)

        # 2) owner 身份在「名下另一个 agent」绑定账户创建：可创建且归属 owner、agent 自动解析
        r2, v2 = await _create_rule(
            api_client,
            owner,
            account_id=second.account_id,
            name="owner 第二账户规则",
            rule_key=f"own2_{tenant.tag.replace('-', '_')}",
            spec=spec2,
        )
        detail2 = await api_client.get(f"/api/v1/strategy/rules/{r2}", headers=owner)
        assert detail2.status_code == 200, detail2.text
        rule2 = detail2.json()["data"]["fact"]["rule"]
        assert rule2["created_by_type"] == "owner"
        assert rule2["created_by_actor_id"] == f"user:{tenant.user_id}"
        assert rule2["agent_id"] == str(second.agent_id)
        assert rule2["user_id"] == str(tenant.user_id)

        # 3) 跨自己名下账户可管理（存草稿 + 校验）
        saved = await api_client.put(
            f"/api/v1/strategy/rules/{r2}/versions/{v2}",
            headers=owner,
            json={"spec": spec2},
        )
        assert saved.status_code == 200, saved.text
        validated = await api_client.post(
            f"/api/v1/strategy/rules/{r2}/versions/{v2}/validate", headers=owner
        )
        assert validated.status_code == 200, validated.text
        assert validated.json()["data"]["fact"]["version"]["status"] == "validated"

        # 4) owner 列表跨自己名下所有账户（两条都在）
        listed = await api_client.get("/api/v1/strategy/rules", headers=owner)
        assert listed.status_code == 200, listed.text
        owner_ids = {item["id"] for item in listed.json()["data"]["fact"]["items"]}
        assert {r1, r2} <= owner_ids

        # 5) 显式 X-Arena-Agent → 仍按 agent：只见自己 agent 的规则、跨账户 404/403
        agent1 = {**owner, "X-Arena-Agent": str(tenant.agent_id)}
        a_list = await api_client.get("/api/v1/strategy/rules", headers=agent1)
        assert a_list.status_code == 200, a_list.text
        agent_ids = {item["id"] for item in a_list.json()["data"]["fact"]["items"]}
        assert r1 in agent_ids and r2 not in agent_ids
        assert (
            await api_client.get(f"/api/v1/strategy/rules/{r2}", headers=agent1)
        ).status_code == 404
        cross = await api_client.post(
            "/api/v1/strategy/rules",
            headers=agent1,
            json={
                "account_id": str(second.account_id),
                "name": "agent 越权账户",
                "spec": spec2,
            },
        )
        assert cross.status_code == 403
        assert cross.json()["data"]["code"] == "strategy.rule.account_forbidden"

        # 显式 header 创建仍归 agent
        r3, _v3 = await _create_rule(
            api_client,
            agent1,
            account_id=tenant.account_id,
            name="agent 凭证规则",
            rule_key=f"agt1_{tenant.tag.replace('-', '_')}",
            spec=spec1,
        )
        detail3 = await api_client.get(f"/api/v1/strategy/rules/{r3}", headers=owner)
        rule3 = detail3.json()["data"]["fact"]["rule"]
        assert rule3["created_by_type"] == "agent"
        assert rule3["created_by_actor_id"] == str(tenant.agent_id)

        # 6) agent apikey → 仍按 agent 范围
        k_list = await api_client.get(
            "/api/v1/strategy/rules", headers=tenant.agent_headers
        )
        k_ids = {item["id"] for item in k_list.json()["data"]["fact"]["items"]}
        assert r1 in k_ids and r3 in k_ids and r2 not in k_ids
        assert (
            await api_client.get(
                f"/api/v1/strategy/rules/{r2}", headers=tenant.agent_headers
            )
        ).status_code == 404

        # 7) admin 仍只读（创建 403、resume 403）且可紧急退役
        admin = env.admin_headers
        admin_list = await api_client.get("/api/v1/strategy/rules", headers=admin)
        admin_ids = {item["id"] for item in admin_list.json()["data"]["fact"]["items"]}
        assert {r1, r2, r3} <= admin_ids
        admin_create = await api_client.post(
            "/api/v1/strategy/rules",
            headers=admin,
            json={
                "account_id": str(tenant.account_id),
                "name": "admin 越权创建",
                "spec": spec1,
            },
        )
        assert admin_create.status_code == 403
        assert admin_create.json()["data"]["code"] == "strategy.admin_readonly"
        admin_resume = await api_client.post(
            f"/api/v1/strategy/rules/{r1}/versions/{v1}/resume", headers=admin, json={}
        )
        assert admin_resume.status_code == 403
        assert admin_resume.json()["data"]["code"] == "strategy.admin_readonly"
        admin_retire = await api_client.post(
            f"/api/v1/strategy/rules/{r2}/retire",
            headers=admin,
            json={"confirm": True, "reason": "管理员紧急退役"},
        )
        assert admin_retire.status_code == 200, admin_retire.text
        assert admin_retire.json()["data"]["fact"]["rule_status"] == "retired"
    finally:
        await _cleanup_second_agent(second)
