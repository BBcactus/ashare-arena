"""item 640 S2：门槛 / 影子 / 启用 / 信号 REST 接口 + 身份隔离 + 口径。

覆盖 #9–#13、#18：
- owner 自己规则可写可读；别的 owner 与无关 agent 404；admin 可读、写 403 strategy.admin_readonly；
- 门槛通过 → replay_checked + append-only 记录 + 审计；未通过 → 200 + conclusion_allowed=false
  + reason_code 且版本留 validated（不误转状态）；
- 进影子：replay_checked 才允许；重置观测起点；GET shadow 给资格进度与配置 gap；
- 启用：门槛过期 409 strategy.gate_expired；影子未达资格 409 strategy.state_conflict（gap 列
  未满足项）；总闸阻断 409 strategy.switch_blocked；全部满足 shadow → active；
- 参数错误 422（日期/范围/config/signals 过滤/分页）；功能关闭 503 strategy.feature_disabled。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.main import app as real_app
from app.shared.infra.db import session_scope
from app.shared.kernel.result import ok
from tests.test_strategy_rules_db import (
    PASSWORD,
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

RULE_SCOPE_TABLES = (
    "strategy_replay_gate",
    "strategy_shadow_observation",
    "strategy_signal",
    "strategy_code_state",
    "strategy_daily_state",
    "strategy_skip_stat",
)


class Env(NamedTuple):
    o: Tenant
    b: Tenant
    a: Tenant
    o_user_headers: dict[str, str]
    b_user_headers: dict[str, str]
    a_user_headers: dict[str, str]
    admin_headers: dict[str, str]
    admin_session_id: uuid.UUID
    admin_user_id: uuid.UUID


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def env(api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Env]:
    monkeypatch.setattr(settings, "strategy_rules_enabled", True)
    monkeypatch.setattr(settings, "quote_stream_enabled", False)
    o = await _seed_tenant(api_client, disable_agent=True)
    b = await _seed_tenant(api_client, disable_agent=True)
    a = await _seed_tenant(api_client)
    admin_user_id, admin_session_id, admin_headers = await _seed_admin()
    try:
        yield Env(
            o=o,
            b=b,
            a=a,
            o_user_headers=await _login(api_client, o),
            b_user_headers=await _login(api_client, b),
            a_user_headers=await _login(api_client, a),
            admin_headers=admin_headers,
            admin_session_id=admin_session_id,
            admin_user_id=admin_user_id,
        )
    finally:
        for tenant in (o, b, a):
            async with session_scope() as session:
                await session.execute(
                    text(
                        "DELETE FROM audit_log WHERE subject_type IN "
                        "('strategy_rule','strategy_rule_version','strategy_account_switch',"
                        " 'strategy_replay_gate','strategy_shadow_observation','strategy_signal') "
                        "AND detail->>'rule_id' IN (SELECT id::text FROM strategy_rule "
                        "WHERE account_id = :aid)"
                    ),
                    {"aid": tenant.account_id},
                )
            await _cleanup_tenant(tenant)
        await _cleanup_admin(admin_user_id, admin_session_id)


class _FakeReplay:
    """替身 636 回放通道：默认返回通过门槛的 fact；可切换为失败。"""

    def __init__(self, mode: str = "pass") -> None:
        self.mode = mode if hasattr(self, "mode") else "pass"
        self.calls: list[dict[str, Any]] = []

    def __call__(self, session: Any) -> Any:
        return self

    async def trading_days(self, start_date: date, end_date: date) -> tuple[date, ...]:
        days: list[date] = []
        cursor = start_date
        while cursor <= end_date:
            if cursor.weekday() < 5:
                days.append(cursor)
            cursor += timedelta(days=1)
        return tuple(days)

    async def execute(self, payload: dict[str, Any]) -> Any:
        self.calls.append(dict(payload))
        strategy = payload.get("strategy") or {}
        spec_hash = strategy.get("spec_hash")
        days = await self.trading_days(
            date.fromisoformat(payload["start_date"]),
            date.fromisoformat(payload["end_date"]),
        )
        passed = self.mode == "pass"
        summary = {
            "initial_capital": "1000000.00",
            "final_equity": "1005000.00" if passed else "1000000.00",
            "total_return": "0.005" if passed else "0",
            "closed_trades": 40 if passed else 0,
            "wins": 22 if passed else 0,
            "losses": 18 if passed else 0,
            "trading_days": len(days),
            "missing_data_ratio": "0.01" if passed else "0.4",
            "orders_submitted": 80 if passed else 0,
            "orders_filled": 80 if passed else 0,
            "warnings": [] if passed else ["样本不足"],
            "conclusion_allowed": passed,
            "conclusion_note": "ok" if passed else "closed_trades < 30",
        }
        fact = {
            "engine_version": "intraday-replay/1",
            "input": {
                "engine_version": "intraday-replay/1",
                "spec_hash": spec_hash,
                "data_fingerprint": "fp-640",
                "feature_catalog_version": "strategy-features.v1",
                "dsl_version": "strategy-dsl.v1",
            },
            "summary": summary,
        }
        return ok(
            fact,
            evidence="intraday_replay: fake",
            as_of=datetime(2026, 11, 20, 7, 0, tzinfo=UTC),
        )


def _set_replay(monkeypatch: pytest.MonkeyPatch, mode: str = "pass") -> _FakeReplay:
    fake = _FakeReplay()
    fake.mode = mode
    monkeypatch.setattr("app.strategy.api.rule_routes.SqlRuleReplayRunner", lambda _s: fake)
    return fake


async def _create_validated_rule(
    api_client: AsyncClient,
    headers: dict[str, str],
    tenant: Tenant,
    *,
    codes: list[str] | None = None,
) -> tuple[int, int]:
    spec = _valid_spec(
        budget_id=tenant.budget_id,
        playbook_key=tenant.playbook_key,
        codes=codes,
    )
    created = await api_client.post(
        "/api/v1/strategy/rules",
        headers=headers,
        json={
            "account_id": str(tenant.account_id),
            "name": "S2 门槛测试规则",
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
    assert validated.json()["data"]["fact"]["version"]["status"] == "validated"
    return rule_id, version


async def _audit_actions(rule_id: int) -> list[tuple[str, str, str]]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT action, actor_type, subject_type FROM audit_log "
                    "WHERE detail->>'rule_id' = :rid AND action LIKE 'strategy.rule.%' "
                    "ORDER BY id"
                ),
                {"rid": str(rule_id)},
            )
        ).all()
    return [(r[0], r[1], r[2]) for r in rows]


async def _set_agent_autoexec(agent_id: uuid.UUID, enabled: bool) -> None:
    async with session_scope() as session:
        await session.execute(
            text("UPDATE agent SET autoexec_enabled = :on WHERE id = :aid"),
            {"on": enabled, "aid": agent_id},
        )


async def _enable_agent(agent_id: uuid.UUID) -> None:
    """激活前置：agent 未删除 + status=active + autoexec_enabled=true。"""
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE agent SET status = 'active', autoexec_enabled = true, deleted_at = NULL "
                "WHERE id = :aid"
            ),
            {"aid": agent_id},
        )


async def _force_qualified_observation(version_id: int) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE strategy_shadow_observation "
                "SET covered_seconds = 1800, evaluations = 20, invariant_errors = 0 "
                "WHERE version_id = :vid"
            ),
            {"vid": version_id},
        )


async def _version_id(rule_id: int, version: int) -> int:
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    text(
                        "SELECT id FROM strategy_rule_version "
                        "WHERE rule_id = :rid AND version = :v"
                    ),
                    {"rid": rule_id, "v": version},
                )
            ).scalar_one()
        )


async def test_gate_pass_shadow_activate_full_flow(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = env.o
    headers = env.o_user_headers
    fake = _set_replay(monkeypatch, "pass")
    rule_id, version = await _create_validated_rule(api_client, headers, tenant)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}"

    # 未跑门槛前 GET shadow/replay-gate 不报错，gap 说明状态
    gate_empty = await api_client.get(f"{base}/replay-gate", headers=headers)
    assert gate_empty.status_code == 200
    empty_fact = gate_empty.json()["data"]["fact"]
    assert empty_fact["replay_gate"] is None
    assert gate_empty.json()["data"]["gap"] == "尚未运行回放门槛"
    shadow_empty = await api_client.get(f"{base}/shadow", headers=headers)
    assert shadow_empty.status_code == 200
    assert shadow_empty.json()["data"]["gap"]

    # #9 门槛接口：默认最近 20 交易日 + config 透传
    resp = await api_client.post(f"{base}/replay-gate", headers=headers, json={})
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    fact = data["fact"]
    assert fact["conclusion_allowed"] is True
    assert fact["reason_code"] is None
    assert fact["status"] == "replay_checked"
    assert fact["replay_gate"]["conclusion_allowed"] is True
    assert fact["replay_gate"]["gate_valid"] is True
    assert fact["replay_gate"]["gate_expires_at"]
    assert fact["spec_hash"] == fact["replay_gate"]["spec_hash"]
    assert len(fake.calls) == 1
    sent = fake.calls[0]
    assert sent["strategy"]["kind"] == "rule"
    assert sent["strategy"]["spec_hash"] == fact["spec_hash"]
    assert sent["strategy"]["rule_spec"]["universe"]["codes"] == ["600519", "000001"]
    assert sent["config"]["let_ratio"] == 1.0
    assert sent["config"]["queue_enabled"] is True
    assert sent["config"]["max_book_age_seconds"] == 10
    assert sent["config"]["max_quote_age_seconds"] == 60
    assert sent["config"]["max_orders"] == 6 * 20
    assert "allowed_boards" in sent["config"]["account_rules"]
    assert (date.fromisoformat(sent["end_date"]) - date.fromisoformat(sent["start_date"])).days <= 36

    # #10 GET replay-gate：最新记录 + summary
    got = await api_client.get(f"{base}/replay-gate", headers=headers)
    assert got.status_code == 200
    gfact = got.json()["data"]["fact"]
    assert gfact["replay_gate"]["id"] == fact["replay_gate"]["id"]
    assert gfact["summary"]["closed_trades"] == 40
    assert gfact["data_fingerprint"] == "fp-640"
    assert gfact["gate_valid"] is True
    assert got.json()["data"]["gap"] is None

    # 规则详情已带上 replay_gate
    detail = await api_client.get(f"/api/v1/strategy/rules/{rule_id}", headers=headers)
    assert detail.status_code == 200
    dfact = detail.json()["data"]["fact"]
    assert dfact["replay_gate"]["conclusion_allowed"] is True
    assert dfact["shadow"] is None

    # #11 进影子
    entered = await api_client.post(f"{base}/shadow", headers=headers)
    assert entered.status_code == 200, entered.text
    efact = entered.json()["data"]["fact"]
    assert efact["status"] == "shadow"
    assert efact["shadow_reset"] is True
    assert efact["observation"]["covered_seconds"] == 0
    assert efact["observation"]["qualification"]["met"] is False

    # #12 GET shadow：配置不一致 gap 标明，观察进度四项齐全
    shadow = await api_client.get(f"{base}/shadow", headers=headers)
    assert shadow.status_code == 200
    sdata = shadow.json()["data"]
    assert sdata["fact"]["status"] == "shadow"
    assert sdata["fact"]["gate_valid"] is True
    thresholds = sdata["fact"]["thresholds"]
    assert thresholds["min_covered_seconds"] == 1800
    assert thresholds["min_evaluations"] == 20
    assert thresholds["max_signals_per_day"] == 2000
    assert "quote_stream_enabled=false" in sdata["gap"]
    unmet = sdata["fact"]["observation"]["qualification"]["unmet"]
    assert "shadow.insufficient_coverage" in unmet
    assert "shadow.insufficient_evals" in unmet

    # #13 启用：影子未达资格 → 409 strategy.state_conflict；重复进影子 → 409 invalid_transition
    reenter = await api_client.post(f"{base}/shadow", headers=headers)
    assert reenter.status_code == 409
    assert reenter.json()["data"]["code"] == "state.invalid_transition"
    blocked = await api_client.post(f"{base}/activate", headers=headers)
    assert blocked.status_code == 409
    body = blocked.json()
    assert body["data"]["code"] == "strategy.state_conflict"
    assert "shadow.insufficient_coverage" in body["data"]["detail"]["unmet"]

    # 影子达标但总闸（autoexec）未开 → 409 strategy.switch_blocked
    vid = await _version_id(rule_id, version)
    await _force_qualified_observation(vid)
    await _enable_agent(tenant.agent_id)
    await _set_agent_autoexec(tenant.agent_id, False)
    switch_blocked = await api_client.post(f"{base}/activate", headers=headers)
    assert switch_blocked.status_code == 409
    assert switch_blocked.json()["data"]["code"] == "strategy.switch_blocked"
    assert "autoexec_disabled" in switch_blocked.json()["data"]["detail"]["blocked"]

    # 全绿 → active（agent 需 active + autoexec_enabled；种子租户默认停用）
    await _enable_agent(tenant.agent_id)
    activated = await api_client.post(f"{base}/activate", headers=headers)
    assert activated.status_code == 200, activated.text
    afact = activated.json()["data"]["fact"]
    assert afact["status"] == "active"
    assert afact["activated_at"]

    actions = [a for a, _t, _s in await _audit_actions(rule_id)]
    assert "strategy.rule.gate_recorded" in actions
    assert "strategy.rule.shadow_entered" in actions
    assert "strategy.rule.activated" in actions
    # 审计 detail 必须带 rule_key（POST replay-gate 曾从 gate_payload 里读到 None）
    async with session_scope() as session:
        keyed = (
            await session.execute(
                text(
                    "SELECT action, detail->>'rule_key' FROM audit_log "
                    "WHERE detail->>'rule_id' = :rid AND action IN "
                    "('strategy.rule.gate_recorded','strategy.rule.shadow_entered',"
                    "'strategy.rule.activated')"
                ),
                {"rid": str(rule_id)},
            )
        ).all()
    expected_key = f"rule_{tenant.tag.replace('-', '_')}"
    assert {action for action, _k in keyed} >= {
        "strategy.rule.gate_recorded",
        "strategy.rule.shadow_entered",
        "strategy.rule.activated",
    }
    assert all(k == expected_key for _a, k in keyed)

    # #18 信号列表（空）
    signals = await api_client.get(f"{base}/signals", headers=headers)
    assert signals.status_code == 200
    sig_fact = signals.json()["data"]["fact"]
    assert sig_fact["items"] == [] and sig_fact["total"] == 0


async def test_gate_failure_keeps_validated_and_exposes_summary(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = env.o
    headers = env.o_user_headers
    _set_replay(monkeypatch, "fail")
    rule_id, version = await _create_validated_rule(api_client, headers, tenant)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}"

    resp = await api_client.post(f"{base}/replay-gate", headers=headers, json={})
    assert resp.status_code == 200, resp.text
    fact = resp.json()["data"]["fact"]
    assert fact["conclusion_allowed"] is False
    assert fact["reason_code"] == "gate.insufficient_trades"
    assert fact["status"] == "validated"  # 失败不转状态
    assert fact["summary"]["closed_trades"] == 0
    assert fact["summary"]["warnings"] == ["样本不足"]
    assert fact["replay_gate"]["gate_valid"] is False

    # GET 仍能取到失败摘要与 gap
    got = await api_client.get(f"{base}/replay-gate", headers=headers)
    assert got.status_code == 200
    data = got.json()["data"]
    assert data["fact"]["replay_gate"]["conclusion_allowed"] is False
    assert data["fact"]["summary"]["closed_trades"] == 0
    assert data["gap"] == "门槛未通过：gate.insufficient_trades"
    assert data["fact"]["gate_valid"] is False

    # 失败版本不能进影子（状态仍 validated → 409 invalid_transition）
    shadow = await api_client.post(f"{base}/shadow", headers=headers)
    assert shadow.status_code == 409
    assert shadow.json()["data"]["code"] == "state.invalid_transition"

    # 失败后再跑一次通过 → 版本转 replay_checked，记录 append-only（两条）
    _set_replay(monkeypatch, "pass")
    retry = await api_client.post(f"{base}/replay-gate", headers=headers, json={})
    assert retry.status_code == 200
    assert retry.json()["data"]["fact"]["status"] == "replay_checked"
    async with session_scope() as session:
        count = int(
            (
                await session.execute(
                    text("SELECT count(*) FROM strategy_replay_gate WHERE version_id = :v"),
                    {"v": await _version_id(rule_id, version)},
                )
            ).scalar_one()
        )
    assert count == 2


async def test_gate_expired_blocks_shadow_and_activate(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = env.o
    headers = env.o_user_headers
    _set_replay(monkeypatch, "pass")
    rule_id, version = await _create_validated_rule(api_client, headers, tenant)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}"
    resp = await api_client.post(f"{base}/replay-gate", headers=headers, json={})
    assert resp.status_code == 200
    vid = await _version_id(rule_id, version)
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE strategy_replay_gate SET created_at = now() - interval '31 days' "
                "WHERE version_id = :v"
            ),
            {"v": vid},
        )
    shadow = await api_client.post(f"{base}/shadow", headers=headers)
    assert shadow.status_code == 409
    assert shadow.json()["data"]["code"] == "strategy.gate_expired"
    got = await api_client.get(f"{base}/replay-gate", headers=headers)
    assert got.status_code == 200
    assert got.json()["data"]["fact"]["gate_valid"] is False
    assert "过期" in (got.json()["data"]["gap"] or "")


async def test_activation_requires_shadow_and_gate_before_state_checks(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = env.o
    headers = env.o_user_headers
    _set_replay(monkeypatch, "pass")
    rule_id, version = await _create_validated_rule(api_client, headers, tenant)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}"
    # validated 状态直接 activate → 409 invalid_transition
    resp = await api_client.post(f"{base}/activate", headers=headers)
    assert resp.status_code == 409
    assert resp.json()["data"]["code"] == "state.invalid_transition"

    # 门槛后（replay_checked）activate → invalid_transition（不在 ACTIVATE_SOURCES）
    assert (await api_client.post(f"{base}/replay-gate", headers=headers, json={})).status_code == 200
    resp2 = await api_client.post(f"{base}/activate", headers=headers)
    assert resp2.status_code == 409
    assert resp2.json()["data"]["code"] == "state.invalid_transition"


async def test_identity_isolation_admin_readonly_and_not_found(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_replay(monkeypatch, "pass")
    rule_id, version = await _create_validated_rule(api_client, env.o_user_headers, env.o)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}"

    # 坏凭证 → 401（dev 环境无凭证会走本地兜底身份，因此用坏 token 验证鉴权口径）
    unauth = await api_client.post(
        f"{base}/replay-gate",
        headers={"Authorization": "Bearer not.a.jwt"},
        json={},
    )
    assert unauth.status_code == 401

    # admin 写 → 403 strategy.admin_readonly
    admin_post = await api_client.post(
        f"{base}/replay-gate", headers=env.admin_headers, json={}
    )
    assert admin_post.status_code == 403
    assert admin_post.json()["data"]["code"] == "strategy.admin_readonly"
    admin_shadow = await api_client.post(f"{base}/shadow", headers=env.admin_headers)
    assert admin_shadow.status_code == 403
    admin_activate = await api_client.post(f"{base}/activate", headers=env.admin_headers)
    assert admin_activate.status_code == 403

    # owner 先跑通门槛进影子，便于验证读路径隔离
    ok_gate = await api_client.post(f"{base}/replay-gate", headers=env.o_user_headers, json={})
    assert ok_gate.status_code == 200
    ok_shadow = await api_client.post(f"{base}/shadow", headers=env.o_user_headers)
    assert ok_shadow.status_code == 200

    # 别的 owner（b）与无关 agent（a）：不可见 404
    for headers in (env.b_user_headers, env.a.agent_headers):
        for method, path, body in (
            ("get", f"{base}/replay-gate", None),
            ("post", f"{base}/replay-gate", {}),
            ("get", f"{base}/shadow", None),
            ("post", f"{base}/shadow", None),
            ("post", f"{base}/activate", None),
            ("get", f"{base}/signals", None),
        ):
            resp = await api_client.request(
                method, path, headers=headers, json=body if body is not None else None
            )
            assert resp.status_code == 404, f"{method} {path}: {resp.status_code} {resp.text}"
            assert resp.json()["data"]["code"] == "strategy.rule_not_found"

    # admin 读：三类只读接口均可
    for path in (f"{base}/replay-gate", f"{base}/shadow", f"{base}/signals"):
        resp = await api_client.get(path, headers=env.admin_headers)
        assert resp.status_code == 200, f"{path}: {resp.text}"

    # 不存在规则 / 不存在版本
    missing = await api_client.get(
        "/api/v1/strategy/rules/99999999/versions/1/signals", headers=env.o_user_headers
    )
    assert missing.status_code == 404
    assert missing.json()["data"]["code"] == "strategy.rule_not_found"
    missing_v = await api_client.get(
        f"/api/v1/strategy/rules/{rule_id}/versions/99/replay-gate", headers=env.o_user_headers
    )
    assert missing_v.status_code == 404
    assert missing_v.json()["data"]["code"] == "strategy.rule_version_not_found"

    # agent 自己的规则（a 创建）可写
    a_rule_id, a_ver = await _create_validated_rule(
        api_client, env.a.agent_headers, env.a
    )
    a_gate = await api_client.post(
        f"/api/v1/strategy/rules/{a_rule_id}/versions/{a_ver}/replay-gate",
        headers=env.a.agent_headers,
        json={},
    )
    assert a_gate.status_code == 200, a_gate.text
    assert a_gate.json()["data"]["fact"]["status"] == "replay_checked"


async def test_feature_disabled_returns_503_and_reads_still_work(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_replay(monkeypatch, "pass")
    rule_id, version = await _create_validated_rule(api_client, env.o_user_headers, env.o)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}"
    monkeypatch.setattr(settings, "strategy_rules_enabled", False)

    for path, body in (
        (f"{base}/replay-gate", {}),
        (f"{base}/shadow", None),
        (f"{base}/activate", None),
    ):
        resp = await api_client.post(path, headers=env.o_user_headers, json=body)
        assert resp.status_code == 503, f"{path}: {resp.status_code} {resp.text}"
        assert resp.json()["data"]["code"] == "strategy.feature_disabled"

    # 读接口仍返回 200
    got = await api_client.get(f"{base}/shadow", headers=env.o_user_headers)
    assert got.status_code == 200
    got_gate = await api_client.get(f"{base}/replay-gate", headers=env.o_user_headers)
    assert got_gate.status_code == 200


async def test_validation_errors_422_and_signals_filters(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = env.o
    headers = env.o_user_headers
    _set_replay(monkeypatch, "pass")
    rule_id, version = await _create_validated_rule(api_client, headers, tenant)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}"

    # 非法日期 → 422
    bad_date = await api_client.post(
        f"{base}/replay-gate", headers=headers, json={"start_date": "not-a-date"}
    )
    assert bad_date.status_code == 422
    assert bad_date.json()["data"]["code"] == "strategy.gate.invalid_request"

    # 跨度 > 36 自然日 → 422 range_too_wide
    wide = await api_client.post(
        f"{base}/replay-gate",
        headers=headers,
        json={"start_date": "2026-01-01", "end_date": "2026-03-01"},
    )
    assert wide.status_code == 422
    assert wide.json()["data"]["code"] == "strategy.gate.range_too_wide"

    # 倒序 → 422 invalid_range
    rev = await api_client.post(
        f"{base}/replay-gate",
        headers=headers,
        json={"start_date": "2026-02-10", "end_date": "2026-02-01"},
    )
    assert rev.status_code == 422
    assert rev.json()["data"]["code"] == "strategy.gate.invalid_range"

    # 未知 config 键 / 试图覆盖服务端冻结字段（account_rules/let_ratio/limits…）→ 422
    for cfg in (
        {"unknown_key": 1},
        {"account_rules": {"allowed_boards": ["main"]}},
        {"let_ratio": 0.5},
        {"limits": {"max_orders": 5}},
    ):
        bad_cfg = await api_client.post(
            f"{base}/replay-gate", headers=headers, json={"config": cfg}
        )
        assert bad_cfg.status_code == 422, cfg
        assert bad_cfg.json()["data"]["code"] == "strategy.gate.invalid_config"

    # 跑通门槛进影子后写入两条影子信号，验证 #18 过滤/分页
    assert (await api_client.post(f"{base}/replay-gate", headers=headers, json={})).status_code == 200
    vid = await _version_id(rule_id, version)
    async with session_scope() as session:
        for idx, (code, mode, status) in enumerate(
            (
                ("600519", "shadow", "shadow"),
                ("000001", "shadow", "shadow"),
                ("600519", "shadow", "error"),
            ),
            start=1,
        ):
            await session.execute(
                text(
                    "INSERT INTO strategy_signal (version_id, rule_id, account_id, code, "
                    " trade_date, fire_seq, leg, mode, status, idempotency_key, "
                    " ref_price, features, snapshot, as_of) "
                    "VALUES (:vid, :rid, :aid, :code, :d, :seq, 'b', :mode, :status, "
                    " :key, 10.20, '{}'::jsonb, '{}'::jsonb, now())"
                ),
                {
                    "vid": vid,
                    "rid": rule_id,
                    "aid": tenant.account_id,
                    "code": code,
                    "d": date(2026, 11, 20),
                    "seq": idx,
                    "mode": mode,
                    "status": status,
                    "key": f"srule:{vid}:{code}:20261120:{idx}:b",
                },
            )

    all_resp = await api_client.get(f"{base}/signals", headers=headers)
    assert all_resp.status_code == 200
    all_fact = all_resp.json()["data"]["fact"]
    assert all_fact["total"] == 3
    assert [it["id"] for it in all_fact["items"]] == sorted(
        [it["id"] for it in all_fact["items"]], reverse=True
    )
    assert all_fact["items"][0]["mode"] == "shadow"

    by_code = await api_client.get(
        f"{base}/signals", headers=headers, params={"code": "600519"}
    )
    assert by_code.json()["data"]["fact"]["total"] == 2
    by_status = await api_client.get(
        f"{base}/signals", headers=headers, params={"status": "shadow"}
    )
    assert by_status.json()["data"]["fact"]["total"] == 2
    by_mode = await api_client.get(
        f"{base}/signals", headers=headers, params={"mode": "live"}
    )
    assert by_mode.json()["data"]["fact"]["total"] == 0
    by_day = await api_client.get(
        f"{base}/signals", headers=headers, params={"trade_date": "2026-11-20"}
    )
    assert by_day.json()["data"]["fact"]["total"] == 3
    # 历史别名 `date` 与规范名 `trade_date` 等价；两个同值同给也接收
    by_day_alias = await api_client.get(
        f"{base}/signals", headers=headers, params={"date": "2026-11-20"}
    )
    assert by_day_alias.status_code == 200
    assert by_day_alias.json()["data"]["fact"]["total"] == 3
    by_day_same = await api_client.get(
        f"{base}/signals",
        headers=headers,
        params={"trade_date": "2026-11-20", "date": "2026-11-20"},
    )
    assert by_day_same.status_code == 200
    assert by_day_same.json()["data"]["fact"]["total"] == 3
    paged = await api_client.get(
        f"{base}/signals", headers=headers, params={"limit": 2, "offset": 1}
    )
    page_fact = paged.json()["data"]["fact"]
    assert page_fact["total"] == 3 and len(page_fact["items"]) == 2
    assert page_fact["limit"] == 2 and page_fact["offset"] == 1

    # 非法过滤值 → 422
    bad_status = await api_client.get(
        f"{base}/signals", headers=headers, params={"status": "bogus"}
    )
    assert bad_status.status_code == 422
    assert bad_status.json()["data"]["code"] == "strategy.signal.invalid_filter"
    bad_mode = await api_client.get(
        f"{base}/signals", headers=headers, params={"mode": "bogus"}
    )
    assert bad_mode.status_code == 422
    bad_day = await api_client.get(
        f"{base}/signals", headers=headers, params={"trade_date": "2026/11/20"}
    )
    assert bad_day.status_code == 422
    assert bad_day.json()["data"]["code"] == "strategy.signal.invalid_filter"
    bad_alias = await api_client.get(
        f"{base}/signals", headers=headers, params={"date": "2026/11/20"}
    )
    assert bad_alias.status_code == 422
    assert bad_alias.json()["data"]["code"] == "strategy.signal.invalid_filter"
    conflict_day = await api_client.get(
        f"{base}/signals",
        headers=headers,
        params={"trade_date": "2026-11-20", "date": "2026-11-19"},
    )
    assert conflict_day.status_code == 422
    assert (
        conflict_day.json()["data"]["code"]
        == "invalid_argument.conflicting_trade_date"
    )
    bad_limit = await api_client.get(
        f"{base}/signals", headers=headers, params={"limit": 0}
    )
    assert bad_limit.status_code == 422


async def test_app_routes_mounted() -> None:
    paths = real_app.openapi()["paths"]
    base = "/api/v1/strategy/rules/{rule_id}/versions/{version}"
    assert f"{base}/replay-gate" in paths
    assert set(paths[f"{base}/replay-gate"]) >= {"get", "post"}
    assert "post" in paths[f"{base}/shadow"]
    assert "get" in paths[f"{base}/shadow"]
    assert "post" in paths[f"{base}/activate"]
    assert "get" in paths[f"{base}/signals"]


async def test_password_constant_still_expected() -> None:
    # 复用 S1 helper 的登录口令（防止 helper 签名漂移）
    assert PASSWORD
    assert Decimal("10.20") > 0


# ---------------------------------------------------------------------------
# 审查修复回归（#1 门槛重跑、#4 四来源启用、#18 绑定一致性、#5 错误码）
# ---------------------------------------------------------------------------


async def _set_version_status(version_id: int, status: str) -> None:
    async with session_scope() as session:
        await session.execute(
            text("UPDATE strategy_rule_version SET status = :s WHERE id = :vid"),
            {"s": status, "vid": version_id},
        )


async def _version_status(version_id: int) -> str:
    async with session_scope() as session:
        return str(
            (
                await session.execute(
                    text("SELECT status FROM strategy_rule_version WHERE id = :vid"),
                    {"vid": version_id},
                )
            ).scalar_one()
        )


async def _age_gates(version_id: int, days: int = 31) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE strategy_replay_gate SET created_at = now() - make_interval(days => :d) "
                "WHERE version_id = :v"
            ),
            {"d": days, "v": version_id},
        )


@asynccontextmanager
async def _kill_switch(enabled: bool) -> AsyncIterator[None]:
    async with session_scope() as session:
        previous = (
            await session.execute(
                text(
                    "SELECT value::text FROM config "
                    "WHERE key = 'risk.kill_switch' AND scope = 'global'"
                )
            )
        ).scalar_one_or_none()
        await session.execute(
            text(
                "INSERT INTO config (key, scope, value) VALUES ('risk.kill_switch', 'global', "
                "CAST(:v AS jsonb)) ON CONFLICT (key, scope) DO UPDATE SET value = EXCLUDED.value"
            ),
            {"v": json.dumps({"enabled": enabled})},
        )
    try:
        yield
    finally:
        async with session_scope() as session:
            if previous is None:
                await session.execute(
                    text(
                        "DELETE FROM config "
                        "WHERE key = 'risk.kill_switch' AND scope = 'global'"
                    )
                )
            else:
                await session.execute(
                    text(
                        "UPDATE config SET value = CAST(:v AS jsonb) "
                        "WHERE key = 'risk.kill_switch' AND scope = 'global'"
                    ),
                    {"v": previous},
                )


async def test_replay_gate_rerun_from_replay_checked_shadow_and_paused(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = env.o
    headers = env.o_user_headers
    _set_replay(monkeypatch, "pass")
    await _enable_agent(tenant.agent_id)
    rule_id, version = await _create_validated_rule(api_client, headers, tenant)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}"
    vid = await _version_id(rule_id, version)

    first = await api_client.post(f"{base}/replay-gate", headers=headers, json={})
    assert first.status_code == 200, first.text
    first_gate_id = first.json()["data"]["fact"]["replay_gate"]["id"]
    assert first.json()["data"]["fact"]["status"] == "replay_checked"

    # 过期后 replay_checked 重跑：允许 → 200，状态保持 replay_checked，latest gate 更新
    await _age_gates(vid)
    expired = await api_client.get(f"{base}/replay-gate", headers=headers)
    assert expired.json()["data"]["fact"]["gate_valid"] is False
    rerun = await api_client.post(f"{base}/replay-gate", headers=headers, json={})
    assert rerun.status_code == 200, rerun.text
    rfact = rerun.json()["data"]["fact"]
    assert rfact["status"] == "replay_checked"
    assert rfact["replay_gate"]["id"] != first_gate_id
    assert rfact["replay_gate"]["gate_valid"] is True
    assert await _version_status(vid) == "replay_checked"
    got = await api_client.get(f"{base}/replay-gate", headers=headers)
    assert got.json()["data"]["fact"]["replay_gate"]["id"] == rfact["replay_gate"]["id"]
    assert got.json()["data"]["fact"]["gate_valid"] is True

    # 进影子 → 过期 → activate 被 gate_expired 拦 → shadow 状态下重跑门槛：
    # 状态保持 shadow（不被误改回 replay_checked），最新 gate 生效可启用
    assert (await api_client.post(f"{base}/shadow", headers=headers)).status_code == 200
    await _age_gates(vid)
    blocked = await api_client.post(f"{base}/activate", headers=headers)
    assert blocked.status_code == 409
    assert blocked.json()["data"]["code"] == "strategy.gate_expired"
    rerun2 = await api_client.post(f"{base}/replay-gate", headers=headers, json={})
    assert rerun2.status_code == 200, rerun2.text
    assert rerun2.json()["data"]["fact"]["status"] == "shadow"
    assert await _version_status(vid) == "shadow"
    shadow = await api_client.get(f"{base}/shadow", headers=headers)
    assert shadow.json()["data"]["fact"]["gate_valid"] is True
    await _force_qualified_observation(vid)
    activated = await api_client.post(f"{base}/activate", headers=headers)
    assert activated.status_code == 200, activated.text
    assert activated.json()["data"]["fact"]["status"] == "active"

    # paused / auto_stopped / standby 也可重跑门槛（保持原状态；standby 门槛过期后
    # 需要原地重跑才能 resume，设计 §5.2 #5/#9）
    for status in ("paused", "auto_stopped", "standby"):
        await _set_version_status(vid, status)
        await _age_gates(vid)
        resp = await api_client.post(f"{base}/replay-gate", headers=headers, json={})
        assert resp.status_code == 200, f"{status}: {resp.text}"
        assert resp.json()["data"]["fact"]["status"] == status
        assert await _version_status(vid) == status


async def test_replay_gate_rejects_draft_active_retired(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = env.o
    headers = env.o_user_headers
    _set_replay(monkeypatch, "pass")
    rule_id, version = await _create_validated_rule(api_client, headers, tenant)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}"
    vid = await _version_id(rule_id, version)

    for status in ("draft", "retired", "active"):
        await _set_version_status(vid, status)
        resp = await api_client.post(f"{base}/replay-gate", headers=headers, json={})
        assert resp.status_code == 409, f"{status}: {resp.text}"
        assert resp.json()["data"]["code"] == "state.invalid_transition"
        assert await _version_status(vid) == status


async def test_activate_from_standby_paused_auto_stopped_demotes_other_active(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = env.o
    headers = env.o_user_headers
    _set_replay(monkeypatch, "pass")
    await _enable_agent(tenant.agent_id)
    rule_id, v1 = await _create_validated_rule(api_client, headers, tenant)
    b1 = f"/api/v1/strategy/rules/{rule_id}/versions/{v1}"
    assert (await api_client.post(f"{b1}/replay-gate", headers=headers, json={})).status_code == 200
    assert (await api_client.post(f"{b1}/shadow", headers=headers)).status_code == 200
    v1_id = await _version_id(rule_id, v1)
    await _force_qualified_observation(v1_id)
    assert (await api_client.post(f"{b1}/activate", headers=headers)).status_code == 200
    assert await _version_status(v1_id) == "active"

    # v2：copy → validate → 门槛通过
    created = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/versions",
        headers=headers,
        json={"copy_from_version": v1},
    )
    assert created.status_code == 200, created.text
    v2 = created.json()["data"]["fact"]["version"]["version"]
    assert v2 == v1 + 1
    b2 = f"/api/v1/strategy/rules/{rule_id}/versions/{v2}"
    assert (await api_client.post(f"{b2}/validate", headers=headers)).status_code == 200
    assert (await api_client.post(f"{b2}/replay-gate", headers=headers, json={})).status_code == 200
    v2_id = await _version_id(rule_id, v2)

    # 三来源均不要求影子资格（无 observation 也能启用）；激活时把同规则旧 active 降为 standby
    for source in ("standby", "paused", "auto_stopped"):
        await _set_version_status(v2_id, source)
        await _set_version_status(v1_id, "active")
        resp = await api_client.post(f"{b2}/activate", headers=headers)
        assert resp.status_code == 200, f"{source}: {resp.text}"
        assert resp.json()["data"]["fact"]["status"] == "active"
        assert await _version_status(v2_id) == "active"
        assert await _version_status(v1_id) == "standby"  # 旧 active 降级
    detail = await api_client.get(f"/api/v1/strategy/rules/{rule_id}", headers=headers)
    dfact = detail.json()["data"]["fact"]
    assert dfact["rule"]["current_version"] == v2
    assert dfact["version"]["status"] == "active"


async def test_activate_failure_reasons_budget_agent_kill_switch_and_max_active(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = env.o
    headers = env.o_user_headers
    _set_replay(monkeypatch, "pass")
    await _enable_agent(tenant.agent_id)
    rule_id, version = await _create_validated_rule(api_client, headers, tenant)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}"
    vid = await _version_id(rule_id, version)
    assert (await api_client.post(f"{base}/replay-gate", headers=headers, json={})).status_code == 200

    async def _activate_from_paused() -> Any:
        await _set_version_status(vid, "paused")
        return await api_client.post(f"{base}/activate", headers=headers)

    # 预算状态非 active → state_conflict budget.inactive
    async with session_scope() as session:
        await session.execute(
            text("UPDATE trial_budget SET status = 'paused' WHERE id = :bid"),
            {"bid": tenant.budget_id},
        )
    try:
        resp = await _activate_from_paused()
        assert resp.status_code == 409
        assert resp.json()["data"]["code"] == "strategy.state_conflict"
        assert "budget.inactive" in resp.json()["data"]["detail"]["unmet"]
    finally:
        async with session_scope() as session:
            await session.execute(
                text("UPDATE trial_budget SET status = 'active' WHERE id = :bid"),
                {"bid": tenant.budget_id},
            )

    # 预算 agent 绑定不一致（预算被改绑别的 agent）→ state_conflict budget.mismatch
    other_agent = uuid.uuid4()
    async with session_scope() as session:
        await session.execute(
            text("UPDATE trial_budget SET agent_id = :aid WHERE id = :bid"),
            {"aid": other_agent, "bid": tenant.budget_id},
        )
    try:
        resp = await _activate_from_paused()
        assert resp.status_code == 409
        assert resp.json()["data"]["code"] == "strategy.state_conflict"
        assert "budget.mismatch" in resp.json()["data"]["detail"]["unmet"]
    finally:
        async with session_scope() as session:
            await session.execute(
                text("UPDATE trial_budget SET agent_id = :aid WHERE id = :bid"),
                {"aid": tenant.agent_id, "bid": tenant.budget_id},
            )

    # 预算账户绑定不一致 → budget.mismatch
    async with session_scope() as session:
        await session.execute(
            text("UPDATE trial_budget SET account_id = :aid WHERE id = :bid"),
            {"aid": uuid.uuid4(), "bid": tenant.budget_id},
        )
    try:
        resp = await _activate_from_paused()
        assert resp.status_code == 409
        assert "budget.mismatch" in resp.json()["data"]["detail"]["unmet"]
    finally:
        async with session_scope() as session:
            await session.execute(
                text("UPDATE trial_budget SET account_id = :aid WHERE id = :bid"),
                {"aid": tenant.account_id, "bid": tenant.budget_id},
            )

    # kill_switch 置位 → switch_blocked kill_switch
    async with _kill_switch(True):
        resp = await _activate_from_paused()
        assert resp.status_code == 409
        assert resp.json()["data"]["code"] == "strategy.switch_blocked"
        assert "kill_switch" in resp.json()["data"]["detail"]["blocked"]

    # agent 非 active → switch_blocked agent_inactive
    async with session_scope() as session:
        await session.execute(
            text("UPDATE agent SET status = 'disabled' WHERE id = :aid"),
            {"aid": tenant.agent_id},
        )
    try:
        resp = await _activate_from_paused()
        assert resp.status_code == 409
        assert resp.json()["data"]["code"] == "strategy.switch_blocked"
        assert "agent_inactive" in resp.json()["data"]["detail"]["blocked"]
    finally:
        async with session_scope() as session:
            await session.execute(
                text("UPDATE agent SET status = 'active' WHERE id = :aid"),
                {"aid": tenant.agent_id},
            )

    # max_active_versions 上限（本规则尚无其它 active，0 上限即拦）→ state_conflict
    monkeypatch.setattr(settings, "strategy_max_active_versions", 0)
    try:
        resp = await _activate_from_paused()
        assert resp.status_code == 409
        assert resp.json()["data"]["code"] == "strategy.state_conflict"
        assert "activate.max_active_versions" in resp.json()["data"]["detail"]["unmet"]
    finally:
        monkeypatch.setattr(settings, "strategy_max_active_versions", 3)

    # 条件恢复后同一 paused 版本可正常启用
    recovered = await _activate_from_paused()
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["data"]["fact"]["status"] == "active"


async def test_validate_budget_agent_mismatch_returns_422(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = env.o
    headers = env.o_user_headers
    _set_replay(monkeypatch, "pass")
    rule_id, version = await _create_validated_rule(api_client, headers, tenant)
    # 新版本 draft（从 v1 复制 spec，bound budget_id 不变）
    created = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/versions",
        headers=headers,
        json={"copy_from_version": version},
    )
    assert created.status_code == 200, created.text
    v2 = created.json()["data"]["fact"]["version"]["version"]
    async with session_scope() as session:
        await session.execute(
            text("UPDATE trial_budget SET agent_id = :aid WHERE id = :bid"),
            {"aid": uuid.uuid4(), "bid": tenant.budget_id},
        )
    try:
        resp = await api_client.post(
            f"/api/v1/strategy/rules/{rule_id}/versions/{v2}/validate", headers=headers
        )
        assert resp.status_code == 422, resp.text
        codes = [e["code"] for e in resp.json()["data"]["detail"]["errors"]]
        assert "binding.budget_mismatch" in codes
    finally:
        async with session_scope() as session:
            await session.execute(
                text("UPDATE trial_budget SET agent_id = :aid WHERE id = :bid"),
                {"aid": tenant.agent_id, "bid": tenant.budget_id},
            )
