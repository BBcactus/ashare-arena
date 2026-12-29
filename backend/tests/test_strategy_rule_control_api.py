"""item 641 S3：策略规则控制面 REST（#14–#17）与权限/审计/健康快照。

覆盖：
- #14 pause：默认 drain-only；cancel_open_buys=true 走撤单回调且失败进 gap 不阻塞；审计；
- #15 resume：paused/auto_stopped → active；门槛过期 409 strategy.gate_expired；总闸 409 strategy.switch_blocked；
- #16 retire：confirm=true 必填（422 strategy.rule.confirm_required）；终态不可 resume（409 state.invalid_transition）；
- #17 strategy-health：13 字段 + gap + 范围（agent 只看自己版本）；
- 权限：owner/agent 自己范围可写；admin 紧急 pause/retire 允许、resume 403 strategy.admin_readonly；
  越权 404；功能开关关闭 503 strategy.feature_disabled。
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
from tests.test_strategy_rule_gate_api import (
    _audit_actions,
    _enable_agent,
    _force_qualified_observation,
    _set_replay,
    _version_id,
)
from tests.test_strategy_rules_db import (
    Tenant,
    _cleanup_admin,
    _cleanup_tenant,
    _login,
    _seed_admin,
    _seed_tenant,
    _valid_spec,
)

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)


class Env(NamedTuple):
    o: Tenant
    b: Tenant
    o_user_headers: dict[str, str]
    b_user_headers: dict[str, str]
    admin_headers: dict[str, str]
    admin_session_id: uuid.UUID
    admin_user_id: uuid.UUID


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def env(api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Env]:
    monkeypatch.setattr(settings, "strategy_rules_enabled", True)
    monkeypatch.setattr(settings, "quote_stream_enabled", False)
    o = await _seed_tenant(api_client, disable_agent=False)
    b = await _seed_tenant(api_client, disable_agent=True)
    admin_user_id, admin_session_id, admin_headers = await _seed_admin()
    try:
        yield Env(
            o=o,
            b=b,
            o_user_headers=await _login(api_client, o),
            b_user_headers=await _login(api_client, b),
            admin_headers=admin_headers,
            admin_session_id=admin_session_id,
            admin_user_id=admin_user_id,
        )
    finally:
        for tenant in (o, b):
            async with session_scope() as session:
                await session.execute(
                    text(
                        "DELETE FROM audit_log WHERE detail->>'rule_id' IN "
                        "(SELECT id::text FROM strategy_rule WHERE account_id = :aid)"
                    ),
                    {"aid": tenant.account_id},
                )
            await _cleanup_tenant(tenant)
        await _cleanup_admin(admin_user_id, admin_session_id)


async def _create_validated(
    api_client: AsyncClient, headers: dict[str, str], tenant: Tenant
) -> tuple[int, int]:
    spec = _valid_spec(budget_id=tenant.budget_id, playbook_key=tenant.playbook_key)
    created = await api_client.post(
        "/api/v1/strategy/rules",
        headers=headers,
        json={
            "account_id": str(tenant.account_id),
            "name": "S3 控制面测试规则",
            "rule_key": f"rule_{tenant.tag.replace('-', '_')}",
            "spec": spec,
        },
    )
    assert created.status_code == 200, created.text
    fact = created.json()["data"]["fact"]
    rule_id = fact["rule"]["id"]
    version = fact["version"]["version"]
    validated = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/versions/{version}/validate",
        headers=headers,
    )
    assert validated.status_code == 200, validated.text
    return rule_id, version


async def _activate(
    api_client: AsyncClient, headers: dict[str, str], tenant: Tenant
) -> tuple[int, int]:
    rule_id, version = await _create_validated(api_client, headers, tenant)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}"
    gate = await api_client.post(f"{base}/replay-gate", headers=headers, json={})
    assert gate.status_code == 200, gate.text
    shadow = await api_client.post(f"{base}/shadow", headers=headers)
    assert shadow.status_code == 200, shadow.text
    vid = await _version_id(rule_id, version)
    await _force_qualified_observation(vid)
    await _enable_agent(tenant.agent_id)
    activated = await api_client.post(f"{base}/activate", headers=headers)
    assert activated.status_code == 200, activated.text
    assert activated.json()["data"]["fact"]["status"] == "active"
    return rule_id, version


async def _version_status(rule_id: int, version: int) -> tuple[str, str]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "SELECT v.status, r.status FROM strategy_rule_version v "
                    "JOIN strategy_rule r ON r.id = v.rule_id "
                    "WHERE v.rule_id = :rid AND v.version = :v"
                ),
                {"rid": rule_id, "v": version},
            )
        ).one()
    return str(row[0]), str(row[1])


async def test_pause_drain_only_then_resume(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_replay(monkeypatch, "pass")
    tenant, headers = env.o, env.o_user_headers
    rule_id, version = await _activate(api_client, headers, tenant)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}"

    paused = await api_client.post(f"{base}/pause", headers=headers, json={})
    assert paused.status_code == 200, paused.text
    data = paused.json()["data"]
    fact = data["fact"]
    assert fact["status"] == "paused"
    assert fact["cancel_open_buys"] is False
    assert fact["cancelled_orders"] == {}
    assert any(p["version"] == version for p in fact["paused_versions"])
    assert data["gap"] is None

    resumed = await api_client.post(f"{base}/resume", headers=headers, json={})
    assert resumed.status_code == 200, resumed.text
    rfact = resumed.json()["data"]["fact"]
    assert rfact["status"] == "active"
    assert rfact["standby"] is False

    actions = [a for a, _t, _s in await _audit_actions(rule_id)]
    assert "strategy.rule.paused" in actions
    assert "strategy.rule.resumed" in actions

    # 再次 pause 但带 cancel_open_buys=true：无在途单时 cancelled_orders 全 0、gap None
    paused2 = await api_client.post(
        f"{base}/pause",
        headers=headers,
        json={"cancel_open_buys": True, "reason": "人工复核"},
    )
    assert paused2.status_code == 200, paused2.text
    fact2 = paused2.json()["data"]["fact"]
    assert fact2["cancel_open_buys"] is True
    assert fact2["cancelled_orders"] == {str(version): 0}
    assert fact2["reason"] == "人工复核"
    # 已 paused 再 pause → 409 state.invalid_transition
    again = await api_client.post(f"{base}/pause", headers=headers, json={})
    assert again.status_code == 409
    assert again.json()["data"]["code"] == "state.invalid_transition"


async def test_resume_auto_stopped_and_gate_checks(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_replay(monkeypatch, "pass")
    tenant, headers = env.o, env.o_user_headers
    rule_id, version = await _activate(api_client, headers, tenant)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}"
    vid = await _version_id(rule_id, version)

    # 模拟 runner 自动停用
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE strategy_rule_version SET status = 'auto_stopped', "
                "auto_stop_reason = 'rejects_limit', auto_stopped_at = now() "
                "WHERE id = :vid"
            ),
            {"vid": vid},
        )
        await session.execute(
            text("UPDATE strategy_rule SET status = 'auto_stopped' WHERE id = :rid"),
            {"rid": rule_id},
        )

    # 门槛过期 → 409 strategy.gate_expired
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE strategy_replay_gate SET created_at = now() - interval '31 days' "
                "WHERE version_id = :v"
            ),
            {"v": vid},
        )
    expired = await api_client.post(f"{base}/resume", headers=headers, json={})
    assert expired.status_code == 409
    assert expired.json()["data"]["code"] == "strategy.gate_expired"

    # 恢复门槛有效；总闸 autoexec 关 → 409 strategy.switch_blocked
    async with session_scope() as session:
        await session.execute(
            text("UPDATE strategy_replay_gate SET created_at = now() WHERE version_id = :v"),
            {"v": vid},
        )
        await session.execute(
            text("UPDATE agent SET autoexec_enabled = false WHERE id = :aid"),
            {"aid": tenant.agent_id},
        )
    blocked = await api_client.post(f"{base}/resume", headers=headers, json={})
    assert blocked.status_code == 409
    assert blocked.json()["data"]["code"] == "strategy.switch_blocked"

    await _enable_agent(tenant.agent_id)
    resumed = await api_client.post(f"{base}/resume", headers=headers, json={})
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["data"]["fact"]["status"] == "active"
    status, _rule_status = await _version_status(rule_id, version)
    assert status == "active"


async def test_retire_requires_confirm_and_is_terminal(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_replay(monkeypatch, "pass")
    tenant, headers = env.o, env.o_user_headers
    rule_id, version = await _activate(api_client, headers, tenant)
    retire_url = f"/api/v1/strategy/rules/{rule_id}/retire"

    missing = await api_client.post(retire_url, headers=headers, json={})
    assert missing.status_code == 422
    assert missing.json()["data"]["code"] == "strategy.rule.confirm_required"

    retired = await api_client.post(
        retire_url,
        headers=headers,
        json={"version": version, "confirm": True, "reason": "下线"},
    )
    assert retired.status_code == 200, retired.text
    fact = retired.json()["data"]["fact"]
    assert fact["scope"] == "version"
    assert fact["rule_status"] == "retired"
    assert fact["version"] == version
    assert any(r["version"] == version and r["status"] == "retired" for r in fact["retired_versions"])

    status, rule_status = await _version_status(rule_id, version)
    assert (status, rule_status) == ("retired", "retired")

    # 终态：不可恢复/暂停
    for action in ("resume", "pause"):
        resp = await api_client.post(
            f"/api/v1/strategy/rules/{rule_id}/versions/{version}/{action}",
            headers=headers,
            json={},
        )
        assert resp.status_code == 409
        assert resp.json()["data"]["code"] == "state.invalid_transition"

    actions = [a for a, _t, _s in await _audit_actions(rule_id)]
    assert "strategy.rule.retired" in actions


async def test_permissions_owner_agent_admin(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_replay(monkeypatch, "pass")
    tenant, headers = env.o, env.o_user_headers
    rule_id, version = await _activate(api_client, headers, tenant)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}"

    # 其它 owner 看不到 → 404
    for path in (f"{base}/pause", f"{base}/resume"):
        resp = await api_client.post(path, headers=env.b_user_headers, json={})
        assert resp.status_code == 404
    resp = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/retire",
        headers=env.b_user_headers,
        json={"version": version, "confirm": True},
    )
    assert resp.status_code == 404

    # admin：可紧急 pause；resume 只读 403；紧急 retire 允许
    admin_pause = await api_client.post(f"{base}/pause", headers=env.admin_headers, json={})
    assert admin_pause.status_code == 200, admin_pause.text
    admin_resume = await api_client.post(f"{base}/resume", headers=env.admin_headers, json={})
    assert admin_resume.status_code == 403
    assert admin_resume.json()["data"]["code"] == "strategy.admin_readonly"
    admin_retire = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/retire",
        headers=env.admin_headers,
        json={"version": version, "confirm": True},
    )
    assert admin_retire.status_code == 200, admin_retire.text
    assert admin_retire.json()["data"]["fact"]["rule_status"] == "retired"


async def test_feature_disabled_returns_503(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "strategy_rules_enabled", False)
    resp = await api_client.post(
        "/api/v1/strategy/rules/1/versions/1/pause", headers=env.o_user_headers, json={}
    )
    assert resp.status_code == 503
    assert resp.json()["data"]["code"] == "strategy.feature_disabled"
    resp2 = await api_client.get("/api/v1/strategy/strategy-health", headers=env.o_user_headers)
    assert resp2.status_code == 200
    assert resp2.json()["data"]["fact"]["enabled"] is False


async def test_strategy_health_fact_shape_and_scope(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_replay(monkeypatch, "pass")
    tenant, headers = env.o, env.o_user_headers
    rule_id, version = await _activate(api_client, headers, tenant)
    vid = await _version_id(rule_id, version)

    resp = await api_client.get("/api/v1/strategy/strategy-health", headers=headers)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    fact = data["fact"]
    expected_keys = {
        "enabled",
        "ring_available",
        "last_tick_at",
        "last_tick_ms",
        "active_versions",
        "shadow_versions",
        "claimed_stale",
        "auto_stopped_24h",
        "expired_gates",
        "kill_switch",
        "account_switches_on",
        "orphan_positions",
        "feature_catalog_version",
    }
    assert set(fact) == expected_keys
    assert fact["enabled"] is True
    assert fact["active_versions"] >= 1
    assert fact["feature_catalog_version"] == "strategy-features.v1"
    assert data["gap"]
    assert "quote_stream_enabled=false" in data["gap"]

    # owner/admin 看全局（§7.5）；agent 只看自己可见范围
    other = await api_client.get("/api/v1/strategy/strategy-health", headers=env.b_user_headers)
    assert other.status_code == 200
    assert other.json()["data"]["fact"]["active_versions"] >= 1

    admin = await api_client.get("/api/v1/strategy/strategy-health", headers=env.admin_headers)
    assert admin.status_code == 200
    assert admin.json()["data"]["fact"]["active_versions"] >= 1

    agent = await api_client.get(
        "/api/v1/strategy/strategy-health", headers=tenant.agent_headers
    )
    assert agent.status_code == 200
    assert agent.json()["data"]["fact"]["active_versions"] == 1

    # 孤儿持仓计数：strategy_position 仍有 qty 且版本退役/停用
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO strategy_position "
                "(version_id, rule_id, account_id, code, qty, avg_cost, updated_at) "
                "VALUES (:vid, :rid, :aid, '600519', 100, 10, now())"
            ),
            {"vid": vid, "rid": rule_id, "aid": tenant.account_id},
        )
        await session.execute(
            text("UPDATE strategy_rule_version SET status = 'auto_stopped' WHERE id = :vid"),
            {"vid": vid},
        )
    after = await api_client.get("/api/v1/strategy/strategy-health", headers=headers)
    assert after.json()["data"]["fact"]["orphan_positions"] == 1


async def test_standby_versions_paused_together(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_replay(monkeypatch, "pass")
    tenant, headers = env.o, env.o_user_headers
    rule_id, v1 = await _activate(api_client, headers, tenant)
    # 同规则新版本 v2 走完整链路启用，v1 应自动降级 standby
    created = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/versions",
        headers=headers,
        json={"copy_from_version": v1},
    )
    assert created.status_code == 200, created.text
    v2 = created.json()["data"]["fact"]["version"]["version"]
    validated = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/versions/{v2}/validate", headers=headers
    )
    assert validated.status_code == 200, validated.text
    base2 = f"/api/v1/strategy/rules/{rule_id}/versions/{v2}"
    assert (await api_client.post(f"{base2}/replay-gate", headers=headers, json={})).status_code == 200
    assert (await api_client.post(f"{base2}/shadow", headers=headers)).status_code == 200
    await _force_qualified_observation(await _version_id(rule_id, v2))
    assert (await api_client.post(f"{base2}/activate", headers=headers)).status_code == 200
    assert (await _version_status(rule_id, v1))[0] == "standby"

    # 暂停 v2 会把同规则 active/standby 一起暂停
    paused = await api_client.post(f"{base2}/pause", headers=headers, json={})
    assert paused.status_code == 200, paused.text
    paused_versions = {p["version"] for p in paused.json()["data"]["fact"]["paused_versions"]}
    assert {v1, v2} <= paused_versions
    assert (await _version_status(rule_id, v1))[0] == "paused"
    assert (await _version_status(rule_id, v2))[0] == "paused"


async def test_single_version_retire_keeps_rule_active_and_repeat_whole_rule_409(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """单版本退役不让规则/其它未 retired 版本失效；整规则重复退役 409 且不重复审计。"""
    _set_replay(monkeypatch, "pass")
    tenant, headers = env.o, env.o_user_headers
    rule_id, v1 = await _activate(api_client, headers, tenant)
    # v2 建为草稿并单版本退役：规则镜像回到仍 active 的 v1
    created = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/versions",
        headers=headers,
        json={"copy_from_version": v1},
    )
    assert created.status_code == 200, created.text
    v2 = created.json()["data"]["fact"]["version"]["version"]
    assert v2 == 2
    retired_v2 = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/retire",
        headers=headers,
        json={"version": v2, "confirm": True},
    )
    assert retired_v2.status_code == 200, retired_v2.text
    fact = retired_v2.json()["data"]["fact"]
    assert fact["scope"] == "version"
    assert fact["rule_status"] == "active"
    assert (await _version_status(rule_id, v2))[0] == "retired"
    assert (await _version_status(rule_id, v1)) == ("active", "active")

    # 新建版本编号仍按全部版本最大值 +1（v3，不复用 v2）
    created3 = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/versions",
        headers=headers,
        json={"copy_from_version": v1},
    )
    assert created3.status_code == 200, created3.text
    v3 = created3.json()["data"]["fact"]["version"]["version"]
    assert v3 == 3

    # 整规则退役：v1 与 v3 一起 retired，rule retired
    whole = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/retire",
        headers=headers,
        json={"confirm": True},
    )
    assert whole.status_code == 200, whole.text
    assert whole.json()["data"]["fact"]["scope"] == "rule"
    assert whole.json()["data"]["fact"]["rule_status"] == "retired"
    assert (await _version_status(rule_id, v1))[0] == "retired"
    assert (await _version_status(rule_id, v3))[0] == "retired"
    actions = await _audit_actions("strategy.rule.retired")
    before = actions.count("strategy.rule.retired")

    # 重复整规则退役 → 409 state.invalid_transition，不新增审计；单版本已 retired 仍 409
    again = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/retire",
        headers=headers,
        json={"confirm": True},
    )
    assert again.status_code == 409, again.text
    assert again.json()["data"]["code"] == "state.invalid_transition"
    again_v = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/retire",
        headers=headers,
        json={"version": v1, "confirm": True},
    )
    assert again_v.status_code == 409, again_v.text
    after = await _audit_actions("strategy.rule.retired")
    assert after.count("strategy.rule.retired") == before


async def test_standby_expired_gate_rerun_keeps_status_then_resume(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """standby 版本门槛过期：可原地重跑门槛（保持 standby，仅更新 replay_gate_id），随后可恢复 active。"""
    _set_replay(monkeypatch, "pass")
    tenant, headers = env.o, env.o_user_headers
    rule_id, version = await _activate(api_client, headers, tenant)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}"
    vid = await _version_id(rule_id, version)

    # 模拟同规则新版本激活把 v1 降级为 standby
    async with session_scope() as session:
        await session.execute(
            text("UPDATE strategy_rule_version SET status = 'standby' WHERE id = :vid"),
            {"vid": vid},
        )
        await session.execute(
            text("UPDATE strategy_rule SET status = 'standby' WHERE id = :rid"),
            {"rid": rule_id},
        )
        old_gate_id = (
            await session.execute(
                text(
                    "SELECT replay_gate_id FROM strategy_rule_version WHERE id = :vid"
                ),
                {"vid": vid},
            )
        ).scalar_one()
        await session.execute(
            text(
                "UPDATE strategy_replay_gate SET created_at = now() - interval '31 days' "
                "WHERE version_id = :v"
            ),
            {"v": vid},
        )

    # 门槛过期 → resume 409 strategy.gate_expired
    expired = await api_client.post(f"{base}/resume", headers=headers, json={})
    assert expired.status_code == 409, expired.text
    assert expired.json()["data"]["code"] == "strategy.gate_expired"

    # standby 可重跑门槛：通过后保持 standby（不转 replay_checked），最新 gate 生效
    rerun = await api_client.post(f"{base}/replay-gate", headers=headers, json={})
    assert rerun.status_code == 200, rerun.text
    rfact = rerun.json()["data"]["fact"]
    assert rfact["status"] == "standby"
    assert rfact["conclusion_allowed"] is True
    assert rfact["replay_gate"]["gate_valid"] is True
    assert rfact["replay_gate"]["id"] != old_gate_id
    assert (await _version_status(rule_id, version))[0] == "standby"

    # 门槛有效后恢复 → active
    resumed = await api_client.post(f"{base}/resume", headers=headers, json={})
    assert resumed.status_code == 200, resumed.text
    r = resumed.json()["data"]["fact"]
    assert r["status"] == "active"
    assert r["standby"] is False
    assert (await _version_status(rule_id, version))[0] == "active"
