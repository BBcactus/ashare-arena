"""item 637 S1：策略规则真库 + 真 app 接口/权限/审计/绑定校验/状态机/开关。

覆盖：
1. 创建规则 + v1 draft、列表/详情可见性（owner/agent 仅自己，admin 只读，越权 404）；
2. 两层校验：静态白名单（422 带 path，状态不变）、DB 绑定（budget/playbook/账户/agent）；
3. 状态机 S1：draft→draft 存草稿、draft→validated 校验；非法转换 409；
4. 新版本：copy_from_version、版本上限 20；
5. 账户开关：owner 自己账户 / admin 全部 / agent 只读自己（写 403）；
6. 审计：动作/主体/结果（校验失败 result=failed）落 audit_log。
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.identity.application.admin_auth import hash_session_token
from app.identity.application.users import RegisterUser
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

PASSWORD = "Passw0rd!23"


class Tenant(NamedTuple):
    tag: str
    user_id: uuid.UUID
    user_principal_id: uuid.UUID
    username: str
    agent_id: uuid.UUID
    agent_principal_id: uuid.UUID
    apikey: str
    account_id: uuid.UUID
    playbook_key: str
    budget_id: int

    @property
    def agent_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.apikey}"}


class Env(NamedTuple):
    # o/b 为 owner 身份（归属账号的 agent 停用 → 用户 JWT 回退 owner actor）；a 为活跃 agent
    o: Tenant
    b: Tenant
    a: Tenant
    o_user_headers: dict[str, str]
    b_user_headers: dict[str, str]
    a_user_headers: dict[str, str]
    admin_headers: dict[str, str]
    admin_session_id: uuid.UUID
    admin_user_id: uuid.UUID


def _valid_spec(
    *,
    budget_id: int,
    playbook_key: str,
    playbook_version: int = 1,
    codes: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "dsl_version": "strategy-dsl.v1",
        "feature_catalog_version": "strategy-features.v1",
        "universe": {"codes": codes or ["600519", "000001"]},
        "entry": {
            "window": {"start": "09:35", "end": "14:55"},
            "when": {"all": [{"feature": "ret_30s", "op": "gt", "value": 0.5}]},
            "sizing_pct": 20,
        },
        "exit": {"time": "14:50"},
        "protect": {"stop_loss_pct": 5},
        "limits": {
            "max_entries_per_day": 3,
            "max_entries_per_code_per_day": 1,
            "max_orders_per_day": 6,
        },
        "binding": {
            "budget_id": budget_id,
            "playbook_key": playbook_key,
            "playbook_version": playbook_version,
        },
    }


async def _seed_tenant(
    api_client: AsyncClient, *, disable_agent: bool = False
) -> Tenant:
    """注册真实用户（可密码登录）+ 名下 agent/绑定账户/playbook/试验预算。"""
    from app.identity.application.agents import IssueApiKey
    from app.trading.infrastructure.models import AgentAccountBinding, CapitalAccount

    tag = f"s1-{uuid.uuid4().hex[:10]}"
    username = f"u{tag}".replace("-", "")
    account_id = uuid.uuid4()
    playbook_key = f"pb_{tag.replace('-', '_')}"

    async with session_scope() as session:
        user = await RegisterUser(SqlIdentityRepository(session)).execute(
            username=username, password=PASSWORD
        )
        user_id = user.id
        principal_id = (
            await session.execute(
                text("SELECT principal_id FROM user_account WHERE id = :uid"),
                {"uid": user_id},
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
                    "owner": user_id,
                },
            )
        ).scalar_one()
        await session.execute(
            text("INSERT INTO wake_policy (agent_id) VALUES (:aid)"), {"aid": agent_id}
        )
        agent = await SqlIdentityRepository(session).get_agent(agent_id)
        assert agent is not None
        plain, _key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name=f"s1-{tag}", ttl_days=1
        )
        session.add(
            CapitalAccount(
                id=account_id,
                principal_id=principal_id,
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
                owner_user_id=user_id,
                is_default=True,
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
            "name": "S1 规则验证打法",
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
            "name": "S1 规则验证预算",
            "playbook_version": 1,
            "max_loss_per_trade": 200,
            "max_cumulative_loss": 500,
            "max_trades_total": 10,
            "max_trades_per_day": 2,
            "idempotency_key": f"idem-{tag}",
        },
    )
    assert budget.status_code == 200, budget.text
    budget_id = budget.json()["data"]["fact"]["budget"]["id"]
    if disable_agent:
        # 用户 JWT 选了停用 agent 时 `current_actor` 回退 owner；真实 owner 视角需要
        # 名下 agent 存在且绑定账户（校验 `_segment_ok`），但停用后不能再走 apikey。
        async with session_scope() as session:
            await session.execute(
                text("UPDATE agent SET status = 'disabled' WHERE id = :aid"),
                {"aid": agent_id},
            )
    return Tenant(
        tag=tag,
        user_id=user_id,
        user_principal_id=principal_id,
        username=username,
        agent_id=agent_id,
        agent_principal_id=agent_principal_id,
        apikey=plain,
        account_id=account_id,
        playbook_key=playbook_key,
        budget_id=budget_id,
    )


async def _login(api_client: AsyncClient, tenant: Tenant) -> dict[str, str]:
    resp = await api_client.post(
        "/api/v1/auth/login",
        json={"username": tenant.username, "password": PASSWORD},
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['data']['access_token']}"}


async def _seed_admin() -> tuple[uuid.UUID, uuid.UUID, dict[str, str]]:
    tag = f"s1admin-{uuid.uuid4().hex[:10]}"
    token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO admin_role (name, permissions) "
                "VALUES ('super_admin', '[\"*\"]'::jsonb) ON CONFLICT (name) DO NOTHING"
            )
        )
        admin_user_id = (
            await session.execute(
                text(
                    "INSERT INTO admin_user (username, password_hash, role, status) "
                    "VALUES (:username, 'x', 'super_admin', 'active') RETURNING id"
                ),
                {"username": tag},
            )
        ).scalar_one()
        session_id = (
            await session.execute(
                text(
                    "INSERT INTO admin_session "
                    "(admin_user_id, token_hash, expires_at, idle_expires_at) "
                    "VALUES (:uid, :hash, :exp, :idle) RETURNING id"
                ),
                {
                    "uid": admin_user_id,
                    "hash": hash_session_token(token),
                    "exp": now + timedelta(hours=8),
                    "idle": now + timedelta(minutes=30),
                },
            )
        ).scalar_one()
    headers = {
        "cookie": f"{settings.admin_cookie_name}={token}",
        "x-admin-request": "1",
    }
    return admin_user_id, session_id, headers


async def _cleanup_tenant(tenant: Tenant) -> None:
    aid = tenant.account_id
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
            text("DELETE FROM strategy_account_switch WHERE account_id = :aid"),
            {"aid": aid},
        )
        await session.execute(
            text("DELETE FROM strategy_rule WHERE account_id = :aid"), {"aid": aid}
        )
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
        await session.execute(
            text("DELETE FROM trial_budget WHERE account_id = :aid"), {"aid": aid}
        )
        await session.execute(
            text(
                "DELETE FROM audit_log WHERE subject_type = 'playbook' AND subject_id = :key"
            ),
            {"key": tenant.playbook_key},
        )
        await session.execute(
            text("DELETE FROM playbook_version WHERE playbook_key = :key"),
            {"key": tenant.playbook_key},
        )
        await session.execute(
            text("DELETE FROM playbook WHERE key = :key"), {"key": tenant.playbook_key}
        )
        await session.execute(
            text("DELETE FROM oms_trade WHERE account_id = :aid"), {"aid": aid}
        )
        await session.execute(
            text("DELETE FROM oms_position WHERE account_id = :aid"), {"aid": aid}
        )
        await session.execute(
            text("DELETE FROM oms_order WHERE account_id = :aid"), {"aid": aid}
        )
        await session.execute(
            text("DELETE FROM agent_account_binding WHERE account_id = :aid"), {"aid": aid}
        )
        await session.execute(
            text("DELETE FROM capital_account WHERE id = :aid"), {"aid": aid}
        )
        await session.execute(
            text("DELETE FROM apikey WHERE principal_id = :pid"),
            {"pid": tenant.agent_principal_id},
        )
        await session.execute(
            text("DELETE FROM wake_policy WHERE agent_id = :aid"),
            {"aid": tenant.agent_id},
        )
        await session.execute(
            text("DELETE FROM agent WHERE id = :aid"), {"aid": tenant.agent_id}
        )
        await session.execute(
            text("DELETE FROM user_account WHERE id = :uid"), {"uid": tenant.user_id}
        )
        await session.execute(
            text("DELETE FROM principal WHERE id IN (:apid, :upid)"),
            {"apid": tenant.agent_principal_id, "upid": tenant.user_principal_id},
        )


async def _cleanup_admin(admin_user_id: uuid.UUID, session_id: uuid.UUID) -> None:
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM admin_session WHERE id = :sid"), {"sid": session_id}
        )
        await session.execute(
            text("DELETE FROM admin_user WHERE id = :uid"), {"uid": admin_user_id}
        )


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def env(api_client: AsyncClient) -> AsyncIterator[Env]:
    o = await _seed_tenant(api_client, disable_agent=True)
    b = await _seed_tenant(api_client, disable_agent=True)
    a = await _seed_tenant(api_client)
    admin_user_id, admin_session_id, admin_headers = await _seed_admin()
    o_user_headers = await _login(api_client, o)
    b_user_headers = await _login(api_client, b)
    a_user_headers = await _login(api_client, a)
    try:
        yield Env(
            o=o,
            b=b,
            a=a,
            o_user_headers=o_user_headers,
            b_user_headers=b_user_headers,
            a_user_headers=a_user_headers,
            admin_headers=admin_headers,
            admin_session_id=admin_session_id,
            admin_user_id=admin_user_id,
        )
    finally:
        await _cleanup_tenant(o)
        await _cleanup_tenant(b)
        await _cleanup_tenant(a)
        await _cleanup_admin(admin_user_id, admin_session_id)


async def _create_rule(
    api_client: AsyncClient,
    headers: dict[str, str],
    *,
    account_id: uuid.UUID,
    spec: dict[str, Any] | None,
    name: str = "早盘动量试错",
    rule_key: str | None = None,
    agent_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"account_id": str(account_id), "name": name}
    if rule_key is not None:
        body["rule_key"] = rule_key
    if spec is not None:
        body["spec"] = spec
    if agent_id is not None:
        body["agent_id"] = str(agent_id)
    resp = await api_client.post(
        "/api/v1/strategy/rules", headers=headers, json=body
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["fact"]


def _audit_rows_select() -> str:
    return (
        "SELECT action, actor_type, actor_id, subject_type, subject_id, result, detail "
        "FROM audit_log WHERE subject_type IN "
        "('strategy_rule','strategy_rule_version','strategy_account_switch') "
        "ORDER BY id"
    )


async def test_rule_crud_two_layer_validation_state_machine_and_audit(
    env: Env, api_client: AsyncClient
) -> None:
    a = env.o
    user = env.o_user_headers

    # --- 创建规则（owner 自己账户）→ v1 draft，规范 spec + hash
    created = await _create_rule(
        api_client,
        user,
        account_id=a.account_id,
        rule_key=f"rule_{a.tag.replace('-', '_')}",
        spec=_valid_spec(budget_id=a.budget_id, playbook_key=a.playbook_key),
    )
    rule = created["rule"]
    version = created["version"]
    rule_id = rule["id"]
    v1_id = version["id"]
    assert rule["status"] == "draft" and rule["current_version"] == 1
    assert rule["created_by_type"] == "owner" and rule["user_id"] == str(a.user_id)
    assert rule["agent_id"] == str(a.agent_id)
    assert version["status"] == "draft" and version["version"] == 1
    assert version["binding"] == {
        "trial_budget_id": None,
        "playbook_key": None,
        "playbook_version": None,
    }
    # 草稿原样保存；规范化（补默认值）只在校验通过后写回
    assert version["spec"]["entry"]["sizing_pct"] == 20
    assert "cooldown_seconds" not in version["spec"]["entry"]
    assert "max_rejects_per_day" not in version["spec"]["limits"]
    assert len(version["spec_hash"]) == 64
    assert created["current_version"] == 1
    assert created["replay_gate"] is None and created["shadow"] is None
    assert created["auto_stop_reason"] is None
    assert [v["version"] for v in created["versions"]] == [1]

    # 详情/列表可见性：owner、名下 agent、admin 可读；别人 404
    got = await api_client.get(f"/api/v1/strategy/rules/{rule_id}", headers=user)
    assert got.status_code == 200, got.text
    assert got.json()["data"]["fact"]["rule"]["rule_key"].startswith("rule_")

    # o 名下 agent 已停用（用于产生真实 owner actor），其 apikey 不再能读
    disabled_agent = await api_client.get(
        f"/api/v1/strategy/rules/{rule_id}", headers=a.agent_headers
    )
    assert disabled_agent.status_code in (401, 403), disabled_agent.text
    got_admin = await api_client.get(
        f"/api/v1/strategy/rules/{rule_id}", headers=env.admin_headers
    )
    assert got_admin.status_code == 200, got_admin.text
    for other_headers in (env.b_user_headers,):
        resp = await api_client.get(
            f"/api/v1/strategy/rules/{rule_id}", headers=other_headers
        )
        assert resp.status_code == 404, resp.text
        assert resp.json()["data"]["code"] == "strategy.rule_not_found"
        mut = await api_client.put(
            f"/api/v1/strategy/rules/{rule_id}/versions/1",
            headers=other_headers,
            json={"spec": _valid_spec(budget_id=env.b.budget_id, playbook_key=env.b.playbook_key)},
        )
        assert mut.status_code == 404, mut.text

    # 列表：owner/agent 只见自己；admin 全量；过滤 status/account_id
    listed = await api_client.get("/api/v1/strategy/rules", headers=user)
    assert listed.status_code == 200, listed.text
    fact = listed.json()["data"]["fact"]
    assert fact["total"] == 1 and fact["items"][0]["id"] == rule_id
    assert fact["items"][0]["spec_hash"] == version["spec_hash"]
    agent_list = await api_client.get(
        "/api/v1/strategy/rules", headers=env.a.agent_headers
    )
    assert agent_list.json()["data"]["fact"]["total"] == 0
    b_list = await api_client.get("/api/v1/strategy/rules", headers=env.b_user_headers)
    assert b_list.json()["data"]["fact"]["total"] == 0
    admin_list = await api_client.get(
        "/api/v1/strategy/rules",
        headers=env.admin_headers,
        params={"account_id": str(a.account_id)},
    )
    assert admin_list.status_code == 200
    assert admin_list.json()["data"]["fact"]["total"] == 1
    bad_status = await api_client.get(
        "/api/v1/strategy/rules", headers=user, params={"status": "bogus"}
    )
    assert bad_status.status_code == 422
    assert bad_status.json()["data"]["code"] == "strategy.rule.invalid_status"
    shadow_list = await api_client.get(
        "/api/v1/strategy/rules", headers=user, params={"status": "shadow"}
    )
    assert shadow_list.status_code == 200
    assert shadow_list.json()["data"]["fact"]["total"] == 0
    bad_limit = await api_client.get(
        "/api/v1/strategy/rules", headers=user, params={"limit": 999}
    )
    assert bad_limit.status_code == 422  # FastAPI Query le=200

    # 创建参数错误：非法 key/name、重复 key、admin 只读、跨账户、未绑定 agent
    bad_key = await api_client.post(
        "/api/v1/strategy/rules",
        headers=user,
        json={"account_id": str(a.account_id), "name": "x", "rule_key": "BAD-KEY"},
    )
    assert bad_key.status_code == 422
    assert bad_key.json()["data"]["code"] == "strategy.rule_invalid_key"
    bad_name = await api_client.post(
        "/api/v1/strategy/rules",
        headers=user,
        json={"account_id": str(a.account_id), "name": "   "},
    )
    assert bad_name.status_code == 422
    assert bad_name.json()["data"]["code"] == "strategy.rule.invalid_name"
    dup = await api_client.post(
        "/api/v1/strategy/rules",
        headers=user,
        json={
            "account_id": str(a.account_id),
            "name": "重复 key",
            "rule_key": rule["rule_key"],
        },
    )
    assert dup.status_code == 409
    assert dup.json()["data"]["code"] == "strategy.rule_key_conflict"
    admin_create = await api_client.post(
        "/api/v1/strategy/rules",
        headers=env.admin_headers,
        json={"account_id": str(a.account_id), "name": "管理员建规则"},
    )
    assert admin_create.status_code == 403
    assert admin_create.json()["data"]["code"] == "strategy.admin_readonly"
    cross = await api_client.post(
        "/api/v1/strategy/rules",
        headers=env.b_user_headers,
        json={"account_id": str(a.account_id), "name": "跨账户"},
    )
    assert cross.status_code == 403
    assert cross.json()["data"]["code"] == "strategy.rule.account_forbidden"
    unbound = await api_client.post(
        "/api/v1/strategy/rules",
        headers=user,
        json={
            "account_id": str(a.account_id),
            "name": "挂了未绑定 agent",
            "agent_id": str(env.b.agent_id),
        },
    )
    assert unbound.status_code == 422
    assert unbound.json()["data"]["code"] == "binding.agent_not_bound"
    missing_account = await api_client.post(
        "/api/v1/strategy/rules",
        headers=user,
        json={"account_id": str(uuid.uuid4()), "name": "账户不存在"},
    )
    assert missing_account.status_code == 404
    assert missing_account.json()["data"]["code"] == "strategy.account_not_found"

    # --- 存草稿（draft→draft）覆盖整份 spec
    draft_spec = _valid_spec(budget_id=a.budget_id, playbook_key=a.playbook_key)
    draft_spec["entry"]["when"] = {"all": [{"feature": "you_du", "op": "gt", "value": 1}]}
    saved = await api_client.put(
        f"/api/v1/strategy/rules/{rule_id}/versions/1",
        headers=user,
        json={"spec": draft_spec},
    )
    assert saved.status_code == 200, saved.text
    saved_fact = saved.json()["data"]["fact"]
    assert saved_fact["version"]["status"] == "draft"
    assert saved_fact["spec_hash"] != version["spec_hash"]

    # --- 校验失败（静态层）：422 + 逐项 errors/path，状态不变，不写入校验通过戳
    bad_validate = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/versions/1/validate", headers=user
    )
    assert bad_validate.status_code == 422, bad_validate.text
    bad_body = bad_validate.json()
    assert bad_body["data"]["code"] == "strategy.rule.validation_failed"
    bad_fact = bad_body["data"]["fact"]
    assert bad_fact["ok"] is False
    assert bad_fact["rule"]["status"] == "draft"
    assert bad_fact["version"]["status"] == "draft"
    assert [e["code"] for e in bad_body["data"]["detail"]["errors"]] == [
        "spec.unknown_feature"
    ]
    assert bad_body["data"]["detail"]["errors"][0]["path"] == "$.entry.when.all[0].feature"
    assert bad_body["data"]["detail"]["errors"][0]["message"]

    # 空 spec 草稿校验失败（spec.missing_field）：先确认刚创建的 v1 有 spec 被覆盖
    detail_after_fail = await api_client.get(
        f"/api/v1/strategy/rules/{rule_id}", headers=user
    )
    version_after_fail = detail_after_fail.json()["data"]["fact"]["version"]
    assert version_after_fail["status"] == "draft"
    assert version_after_fail["validate_report"]["ok"] is False
    assert version_after_fail["validated_at"] is None

    # --- 存合法草稿 → 校验通过（draft→validated），钉住预算/打法版本
    good_spec = _valid_spec(budget_id=a.budget_id, playbook_key=a.playbook_key)
    good_spec["entry"]["when"] = {
        "any": [
            {"feature": "market_temperature_score", "op": "gte", "value": 60},
            {"feature": "book_imbalance", "op": "gt", "value": 0.3},
        ]
    }
    saved2 = await api_client.put(
        f"/api/v1/strategy/rules/{rule_id}/versions/1",
        headers=user,
        json={"spec": good_spec},
    )
    assert saved2.status_code == 200, saved2.text
    validated = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/versions/1/validate", headers=user
    )
    assert validated.status_code == 200, validated.text
    vfact = validated.json()["data"]["fact"]
    assert vfact["ok"] is True and vfact["errors"] == []
    assert vfact["rule"]["status"] == "validated"
    assert vfact["rule"]["current_version"] == 1
    assert vfact["version"]["status"] == "validated"
    assert vfact["version"]["validated_at"] is not None
    assert vfact["version"]["spec"]["entry"]["cooldown_seconds"] == 300
    assert vfact["version"]["spec"]["entry"]["price_offset_bps"] == 0
    assert vfact["version"]["spec"]["limits"]["max_rejects_per_day"] == 5
    assert vfact["version"]["spec"]["binding"] == {
        "budget_id": a.budget_id,
        "playbook_key": a.playbook_key,
        "playbook_version": 1,
    }
    assert vfact["version"]["binding"] == {
        "trial_budget_id": a.budget_id,
        "playbook_key": a.playbook_key,
        "playbook_version": 1,
    }
    assert vfact["validate_report"]["ok"] is True
    assert vfact["validate_report"]["feature_catalog_version"] == "strategy-features.v1"
    assert vfact["validate_report"]["spec_hash"] == vfact["spec_hash"]
    assert [w["code"] for w in vfact["warnings"]] == ["feature.replay_unavailable"]
    assert [w["feature"] for w in vfact["warnings"]] == ["market_temperature_score"]
    assert vfact["spec_hash"] != saved_fact["spec_hash"]

    # --- 非法状态转换：validated 不能存草稿/再校验；新版本 2 可回到 draft→validated
    again = await api_client.put(
        f"/api/v1/strategy/rules/{rule_id}/versions/1",
        headers=user,
        json={"spec": good_spec},
    )
    assert again.status_code == 409
    assert again.json()["data"]["code"] == "state.invalid_transition"
    again_validate = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/versions/1/validate", headers=user
    )
    assert again_validate.status_code == 409
    assert again_validate.json()["data"]["code"] == "state.invalid_transition"

    new_ver = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/versions",
        headers=user,
        json={"copy_from_version": 1},
    )
    assert new_ver.status_code == 200, new_ver.text
    nv = new_ver.json()["data"]["fact"]
    assert nv["copied_from_version"] == 1
    assert nv["rule"]["current_version"] == 2
    assert nv["rule"]["status"] == "draft"
    assert nv["version"]["version"] == 2 and nv["version"]["status"] == "draft"
    assert nv["version"]["spec"] == vfact["version"]["spec"]
    assert nv["spec_hash"] == vfact["spec_hash"]
    assert nv["version"]["binding"]["trial_budget_id"] is None
    v1_now = await api_client.get(
        f"/api/v1/strategy/rules/{rule_id}", headers=user
    )
    versions_now = v1_now.json()["data"]["fact"]["versions"]
    assert {v["version"]: v["status"] for v in versions_now} == {
        1: "validated",
        2: "draft",
    }
    # admin 不能存草稿/校验
    admin_save = await api_client.put(
        f"/api/v1/strategy/rules/{rule_id}/versions/2",
        headers=env.admin_headers,
        json={"spec": good_spec},
    )
    assert admin_save.status_code == 403
    assert admin_save.json()["data"]["code"] == "strategy.admin_readonly"
    admin_validate = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/versions/2/validate",
        headers=env.admin_headers,
    )
    assert admin_validate.status_code == 403

    # --- 审计落库：created + draft_saved×3 + validated(success/failed) + 新版本 draft_saved
    async with session_scope() as session:
        rows = (await session.execute(text(_audit_rows_select()))).mappings().all()
    own = [r for r in rows if r["actor_id"] == f"user:{a.username}"]
    actions = [r["action"] for r in own]
    assert actions.count("strategy.rule.created") == 1
    assert actions.count("strategy.rule.draft_saved") == 3  # 2 次存草稿 + 1 次新版本
    assert actions.count("strategy.rule.validated") == 2
    created_row = next(r for r in own if r["action"] == "strategy.rule.created")
    assert created_row["actor_type"] == "owner"
    assert created_row["subject_type"] == "strategy_rule"
    assert created_row["subject_id"] == str(rule_id)
    assert created_row["detail"]["actor_scope"] == "owner"
    assert created_row["detail"]["version"] == 1
    validated_rows = [r for r in own if r["action"] == "strategy.rule.validated"]
    assert sorted(r["result"] for r in validated_rows) == ["failed", "success"]
    failed_row = next(r for r in validated_rows if r["result"] == "failed")
    assert failed_row["subject_type"] == "strategy_rule_version"
    assert failed_row["subject_id"] == str(v1_id)
    assert failed_row["detail"]["error_count"] == 1
    assert failed_row["detail"]["error_codes"] == ["spec.unknown_feature"]

    # --- DB 绑定层失败：预算不存在 / 预算不属于本账户或打法不匹配
    bad_binding_rule = await _create_rule(
        api_client,
        user,
        account_id=a.account_id,
        name="绑定不存在预算",
        spec=_valid_spec(budget_id=999_999_999, playbook_key=a.playbook_key),
    )
    bid = bad_binding_rule["rule"]["id"]
    bad_binding = await api_client.post(
        f"/api/v1/strategy/rules/{bid}/versions/1/validate", headers=user
    )
    assert bad_binding.status_code == 422, bad_binding.text
    errs = bad_binding.json()["data"]["detail"]["errors"]
    assert errs == [
        {
            "code": "binding.budget_not_found",
            "path": "$.binding.budget_id",
            "message": errs[0]["message"],
        }
    ]
    # 失败后状态保持 draft，validate_report 记失败摘要
    after = await api_client.get(f"/api/v1/strategy/rules/{bid}", headers=user)
    av = after.json()["data"]["fact"]["version"]
    assert av["status"] == "draft" and av["validate_report"]["ok"] is False
    assert av["validate_report"]["errors"][0]["code"] == "binding.budget_not_found"

    mismatch_rule = await _create_rule(
        api_client,
        user,
        account_id=a.account_id,
        name="预算拼错账户",
        spec=_valid_spec(budget_id=env.b.budget_id, playbook_key=a.playbook_key),
    )
    mid = mismatch_rule["rule"]["id"]
    mismatch = await api_client.post(
        f"/api/v1/strategy/rules/{mid}/versions/1/validate", headers=user
    )
    assert mismatch.status_code == 422, mismatch.text
    assert [e["code"] for e in mismatch.json()["data"]["detail"]["errors"]] == [
        "binding.budget_mismatch"
    ]

    pb_rule = await _create_rule(
        api_client,
        user,
        account_id=a.account_id,
        name="打法版本不存在",
        spec=_valid_spec(
            budget_id=a.budget_id, playbook_key=a.playbook_key, playbook_version=99
        ),
    )
    pid = pb_rule["rule"]["id"]
    pb_missing = await api_client.post(
        f"/api/v1/strategy/rules/{pid}/versions/1/validate", headers=user
    )
    assert pb_missing.status_code == 422, pb_missing.text
    # 预算钉的版本与 spec 不一致 + 该打法版本不存在：两项逐条报出
    assert [e["code"] for e in pb_missing.json()["data"]["detail"]["errors"]] == [
        "binding.budget_mismatch",
        "binding.playbook_not_found",
    ]
    # 绑定层失败都不改状态
    async with session_scope() as session:
        status_rows = (
            await session.execute(
                text(
                    "SELECT r.id, r.status AS rule_status, v.status AS version_status "
                    "FROM strategy_rule r JOIN strategy_rule_version v "
                    "ON v.rule_id = r.id AND v.version = r.current_version "
                    "WHERE r.id = ANY(:ids)"
                ),
                {"ids": [bid, mid, pid]},
            )
        ).all()
    assert {(r.rule_status, r.version_status) for r in status_rows} == {("draft", "draft")}


async def test_rule_agent_permissions_and_version_limit(
    env: Env, api_client: AsyncClient
) -> None:
    a = env.a
    agent = a.agent_headers
    user = env.a_user_headers

    # agent 自己账户建规则 → 归属 agent、user_id 为属主
    created = await _create_rule(
        api_client,
        agent,
        account_id=a.account_id,
        spec=_valid_spec(budget_id=a.budget_id, playbook_key=a.playbook_key),
    )
    rule = created["rule"]
    rule_id = rule["id"]
    assert rule["created_by_type"] == "agent"
    assert rule["agent_id"] == str(a.agent_id)
    assert rule["user_id"] == str(a.user_id)
    assert rule["created_by_actor_id"] == str(a.agent_id)

    # agent 不能建到别人账户；也不能用 agent_id 字段越权
    cross = await api_client.post(
        "/api/v1/strategy/rules",
        headers=agent,
        json={"account_id": str(env.b.account_id), "name": "越权账户"},
    )
    assert cross.status_code == 403
    assert cross.json()["data"]["code"] == "strategy.rule.account_forbidden"

    # 属主可读 agent 建的规则；另一租户（owner/agent）均不可见
    assert (
        await api_client.get(f"/api/v1/strategy/rules/{rule_id}", headers=user)
    ).status_code == 200
    for other in (env.b_user_headers, env.o_user_headers):
        r = await api_client.get(f"/api/v1/strategy/rules/{rule_id}", headers=other)
        assert r.status_code == 404

    # 非名下/越权身份不能校验别人的规则（不可见 → 404）
    r = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/versions/1/validate",
        headers=env.b_user_headers,
    )
    assert r.status_code == 404

    # agent 对自己规则：存草稿 + 校验通过
    saved = await api_client.put(
        f"/api/v1/strategy/rules/{rule_id}/versions/1",
        headers=agent,
        json={
            "spec": _valid_spec(budget_id=a.budget_id, playbook_key=a.playbook_key)
        },
    )
    assert saved.status_code == 200, saved.text
    val = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/versions/1/validate", headers=agent
    )
    assert val.status_code == 200, val.text
    assert val.json()["data"]["fact"]["version"]["status"] == "validated"

    # agent 不能改别人账户（404）且列表只见自己
    b_list = await api_client.get("/api/v1/strategy/rules", headers=agent)
    assert b_list.json()["data"]["fact"]["total"] == 1
    unknown = await api_client.post(
        "/api/v1/strategy/rules/999999999/versions/1/validate", headers=agent
    )
    assert unknown.status_code == 404
    assert unknown.json()["data"]["code"] == "strategy.rule_not_found"

    # 版本上限 20：v1 + 19 个新版本，第 21 个被拒且不落库
    for expected in range(2, 21):
        resp = await api_client.post(
            f"/api/v1/strategy/rules/{rule_id}/versions", headers=agent
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["fact"]["version"]["version"] == expected
    over = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/versions", headers=agent
    )
    assert over.status_code == 409, over.text
    assert over.json()["data"]["code"] == "strategy.rule_version_limit"
    async with session_scope() as session:
        count = (
            await session.execute(
                text("SELECT count(*) FROM strategy_rule_version WHERE rule_id = :rid"),
                {"rid": rule_id},
            )
        ).scalar_one()
        mirror = (
            await session.execute(
                text("SELECT current_version FROM strategy_rule WHERE id = :rid"),
                {"rid": rule_id},
            )
        ).scalar_one()
    assert count == 20 and mirror == 20

    # 审计：agent 动作逐条留痕（11 条以上，含 1 created + 1 draft_saved + 1 validated + 19 新版本）
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT action, actor_type, actor_id, result FROM audit_log "
                    "WHERE subject_type IN ('strategy_rule','strategy_rule_version') "
                    "AND actor_id = :aid ORDER BY id"
                ),
                {"aid": str(a.agent_id)},
            )
        ).all()
    actions = [r.action for r in rows]
    assert actions.count("strategy.rule.created") == 1
    assert actions.count("strategy.rule.draft_saved") == 20
    assert actions.count("strategy.rule.validated") == 1
    assert all(r.actor_type == "agent" and r.result == "success" for r in rows)


async def test_account_switch_permissions_and_audit(
    env: Env, api_client: AsyncClient
) -> None:
    a = env.o
    b = env.b
    user = env.o_user_headers
    admin = env.admin_headers

    # 默认关闭 + 可见性：owner/agent 只见自己账户；admin 见全部
    async def switches(headers: dict[str, str]) -> list[dict[str, Any]]:
        resp = await api_client.get(
            "/api/v1/strategy/account-switches", headers=headers
        )
        assert resp.status_code == 200, resp.text
        fact = resp.json()["data"]["fact"]
        assert fact["total"] == len(fact["items"])
        return fact["items"]

    a_items = await switches(user)
    assert a_items == [
        {
            "account_id": str(a.account_id),
            "account_name": f"账户-{a.tag}",
            "enabled": False,
            "reason": None,
            "by_type": None,
            "by_actor_id": None,
            "updated_at": None,
        }
    ]
    a_agent_items = await switches(env.a.agent_headers)
    assert [i["account_id"] for i in a_agent_items] == [str(env.a.account_id)]
    b_items = await switches(env.b_user_headers)
    assert [i["account_id"] for i in b_items] == [str(b.account_id)]
    admin_items = await switches(admin)
    admin_ids = {i["account_id"] for i in admin_items}
    assert {str(a.account_id), str(b.account_id)} <= admin_ids

    # owner 写自己账户开关（幂等：重复请求 changed=false）
    put = await api_client.put(
        f"/api/v1/strategy/account-switches/{a.account_id}",
        headers=user,
        json={"enabled": True, "reason": "早盘看板开启"},
    )
    assert put.status_code == 200, put.text
    pfact = put.json()["data"]["fact"]
    assert pfact["changed"] is True
    switch = pfact["account_switch"]
    assert switch["account_id"] == str(a.account_id)
    assert switch["enabled"] is True
    assert switch["reason"] == "早盘看板开启"
    assert switch["account_name"] == f"账户-{a.tag}"
    assert switch["by_type"] == "owner"
    assert switch["by_actor_id"] == f"user:{a.user_id}"
    assert switch["updated_at"] is not None

    again = await api_client.put(
        f"/api/v1/strategy/account-switches/{a.account_id}",
        headers=user,
        json={"enabled": True, "reason": "早盘看板开启"},
    )
    assert again.status_code == 200
    assert again.json()["data"]["fact"]["changed"] is False
    assert again.json()["data"]["fact"]["account_switch"]["reason"] == "早盘看板开启"

    # 关掉（reason 可空），再 GET 可见
    off = await api_client.put(
        f"/api/v1/strategy/account-switches/{a.account_id}",
        headers=user,
        json={"enabled": False},
    )
    assert off.status_code == 200
    assert off.json()["data"]["fact"]["account_switch"]["enabled"] is False
    # reason 缺省不清空历史原因（保留上次值）
    assert off.json()["data"]["fact"]["account_switch"]["reason"] == "早盘看板开启"

    # agent 只读：写 403；名单只见自己
    agent_put = await api_client.put(
        f"/api/v1/strategy/account-switches/{a.account_id}",
        headers=env.a.agent_headers,
        json={"enabled": True},
    )
    assert agent_put.status_code == 403
    assert agent_put.json()["data"]["code"] == "strategy.account_switch_forbidden"
    # 跨 owner 写 403；不存在账户 404
    cross = await api_client.put(
        f"/api/v1/strategy/account-switches/{a.account_id}",
        headers=env.b_user_headers,
        json={"enabled": True},
    )
    assert cross.status_code == 403
    assert cross.json()["data"]["code"] == "strategy.rule.account_forbidden"
    missing = await api_client.put(
        f"/api/v1/strategy/account-switches/{uuid.uuid4()}",
        headers=user,
        json={"enabled": True},
    )
    assert missing.status_code == 404
    assert missing.json()["data"]["code"] == "strategy.account_not_found"
    # reason 超长 422
    long_reason = await api_client.put(
        f"/api/v1/strategy/account-switches/{a.account_id}",
        headers=user,
        json={"enabled": True, "reason": "x" * 501},
    )
    assert long_reason.status_code == 422
    assert long_reason.json()["data"]["code"] == "strategy.account_switch.invalid_reason"

    # admin 可写任一账户开关
    admin_put = await api_client.put(
        f"/api/v1/strategy/account-switches/{b.account_id}",
        headers=admin,
        json={"enabled": True, "reason": "管理员总闸"},
    )
    assert admin_put.status_code == 200, admin_put.text
    aswitch = admin_put.json()["data"]["fact"]["account_switch"]
    assert aswitch["enabled"] is True and aswitch["by_type"] == "admin"
    assert aswitch["by_actor_id"].startswith("admin:")
    admin_session = await api_client.get(
        "/api/v1/strategy/account-switches", headers=admin
    )
    by_id = {
        i["account_id"]: i for i in admin_session.json()["data"]["fact"]["items"]
    }
    assert by_id[str(b.account_id)]["enabled"] is True
    assert by_id[str(b.account_id)]["reason"] == "管理员总闸"

    # 审计：owner 3 次（true/同值/关）+ admin 1 次；agent 被拒不留成功审计
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT actor_type, actor_id, action, subject_type, subject_id, result, "
                    "detail FROM audit_log WHERE subject_type = 'strategy_account_switch' "
                    "ORDER BY id"
                )
            )
        ).mappings().all()
    own_rows = [r for r in rows if r["actor_id"] == f"user:{a.username}"]
    assert len(own_rows) == 3
    assert all(r["action"] == "strategy.account_switch.set" for r in own_rows)
    assert all(r["subject_id"] == str(a.account_id) for r in own_rows)
    assert [r["detail"]["enabled"] for r in own_rows] == [True, True, False]
    assert [r["detail"]["changed"] for r in own_rows] == [True, False, True]
    assert all(r["result"] == "success" for r in own_rows)
    admin_rows = [r for r in rows if r["actor_type"] == "admin"]
    assert len(admin_rows) == 1
    assert admin_rows[0]["subject_id"] == str(b.account_id)
    assert admin_rows[0]["detail"]["reason"] == "管理员总闸"
    assert not [r for r in rows if r["actor_type"] == "agent"]
