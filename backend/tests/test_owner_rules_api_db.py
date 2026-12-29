"""owner 规则写入端点（真库 + 真 app）：确认、改、撤销与来源/归属隔离。

钉住：
1. owner 可为自己名下的 agent 新增 `require_limit_up_within`（source=owner），
   第一次保存即生效；同一 agent 同类型唯一；
2. `account_ids` 必须是该 agent 当前有效绑定的账户，未绑定账户 422 `rule.bad_account_scope`；
3. owner 只能改/撤 source=owner 的规则；agent 自设规则返回 403 `rule.source_readonly`；
4. 不是自己的 agent 一律 404（不泄露存在性）；写入落审计 `rule_add` / `rule_update` / `rule_remove`。
"""
from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import date, time
from typing import NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.shared.infra.db import session_scope
from app.shared.kernel.jwt import encode_token
from app.shared.kernel.time import combine_cn

pytestmark = pytest.mark.asyncio(loop_scope="session")


class Fixture(NamedTuple):
    owner_user_id: uuid.UUID
    owner_principal_id: uuid.UUID
    agent_id: uuid.UUID
    agent_principal_id: uuid.UUID
    account_id: uuid.UUID
    other_user_id: uuid.UUID
    other_principal_id: uuid.UUID
    user_headers: dict[str, str]
    other_headers: dict[str, str]


async def _token(principal_id: uuid.UUID, user_id: uuid.UUID, name: str) -> dict[str, str]:
    token, _exp = encode_token(
        subject=principal_id,
        claims={"uid": str(user_id), "name": name},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
    )
    return {"Authorization": f"Bearer {token}"}


async def _create() -> Fixture:
    tag = f"ownerrule-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        owner_principal_id = (
            await session.execute(
                text("INSERT INTO principal (kind, display_name) VALUES ('user', :t) RETURNING id"),
                {"t": tag},
            )
        ).scalar_one()
        owner_user_id = (
            await session.execute(
                text(
                    "INSERT INTO user_account (principal_id, username, password_hash, display_name, status) "
                    "VALUES (:p, :u, 'x', :t, 'active') RETURNING id"
                ),
                {"p": owner_principal_id, "u": tag, "t": tag},
            )
        ).scalar_one()
        agent_principal_id = (
            await session.execute(
                text("INSERT INTO principal (kind, display_name) VALUES ('agent', :t) RETURNING id"),
                {"t": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, owner_user_id, status) "
                    "VALUES (:p, :n, '稳健打板手', :ns, :o, 'active') RETURNING id"
                ),
                {"p": agent_principal_id, "n": tag, "ns": f"agent.{tag}", "o": owner_user_id},
            )
        ).scalar_one()
        await session.execute(text("INSERT INTO wake_policy (agent_id) VALUES (:a)"), {"a": agent_id})
        account_id = (
            await session.execute(
                text(
                    "INSERT INTO capital_account (principal_id, name, cash, withdrawable_cash) "
                    "VALUES (:p, :n, 100000, 100000) RETURNING id"
                ),
                {"p": owner_principal_id, "n": f"模拟-{tag}"},
            )
        ).scalar_one()
        await session.execute(
            text(
                "INSERT INTO agent_account_binding (agent_id, account_id, owner_user_id, is_default) "
                "VALUES (:a, :acct, :o, true)"
            ),
            {"a": agent_id, "acct": account_id, "o": owner_user_id},
        )
        # 另一个无关用户（用于 404 归属隔离）
        other_principal_id = (
            await session.execute(
                text("INSERT INTO principal (kind, display_name) VALUES ('user', :t) RETURNING id"),
                {"t": f"{tag}-other"},
            )
        ).scalar_one()
        other_user_id = (
            await session.execute(
                text(
                    "INSERT INTO user_account (principal_id, username, password_hash, display_name, status) "
                    "VALUES (:p, :u, 'x', :t, 'active') RETURNING id"
                ),
                {"p": other_principal_id, "u": f"{tag}-other", "t": f"{tag}-other"},
            )
        ).scalar_one()
        await session.commit()
    fixture = Fixture(
        owner_user_id=owner_user_id,
        owner_principal_id=owner_principal_id,
        agent_id=agent_id,
        agent_principal_id=agent_principal_id,
        account_id=account_id,
        other_user_id=other_user_id,
        other_principal_id=other_principal_id,
        user_headers={},
        other_headers={},
    )
    headers = await _token(owner_principal_id, owner_user_id, tag)
    other_headers = await _token(other_principal_id, other_user_id, f"{tag}-other")
    return fixture._replace(user_headers=headers, other_headers=other_headers)


async def _drop(f: Fixture) -> None:
    async with session_scope() as session:
        rule_ids = (
            await session.execute(
                text("SELECT id::text FROM trade_rule WHERE agent_id = :a"), {"a": f.agent_id}
            )
        ).scalars().all()
        if rule_ids:
            await session.execute(
                text("DELETE FROM audit_log WHERE subject_type = 'trade_rule' AND subject_id = ANY(:ids)"),
                {"ids": list(rule_ids)},
            )
        for sql, params in [
            ("DELETE FROM trade_rule WHERE agent_id = :a", {"a": f.agent_id}),
            ("DELETE FROM agent_account_binding WHERE agent_id = :a", {"a": f.agent_id}),
            ("DELETE FROM capital_account WHERE id = :c", {"c": f.account_id}),
            ("DELETE FROM wake_policy WHERE agent_id = :a", {"a": f.agent_id}),
            ("DELETE FROM agent WHERE id = :a", {"a": f.agent_id}),
            (
                "DELETE FROM user_account WHERE id IN (:u1, :u2)",
                {"u1": f.owner_user_id, "u2": f.other_user_id},
            ),
            (
                "DELETE FROM principal WHERE id IN (:p1, :p2, :p3)",
                {
                    "p1": f.agent_principal_id,
                    "p2": f.owner_principal_id,
                    "p3": f.other_principal_id,
                },
            ),
        ]:
            await session.execute(text(sql), params)
        await session.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def fixture(api_client: AsyncClient) -> AsyncIterator[Fixture]:
    created = await _create()
    try:
        yield created
    finally:
        await _drop(created)


async def test_owner_rule_add_update_disable_and_remove(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    base = f"/api/v1/my/agents/{fixture.agent_id}/rules"
    body = {
        "rule_type": "require_limit_up_within",
        "params": {"days": 60, "min_times": 1, "account_ids": [str(fixture.account_id)]},
        "note": "近60个已结束交易日至少1次收盘涨停才满足买入必要条件",
    }
    created = await api_client.post(base, json=body, headers=fixture.user_headers)
    assert created.status_code == 200, created.text
    rule = created.json()["data"]
    assert rule["rule_type"] == "require_limit_up_within"
    assert rule["source"] == "owner"
    assert rule["enabled"] is True
    assert rule["params"] == {"days": 60, "min_times": 1, "account_ids": [str(fixture.account_id)]}
    assert rule["note"] == body["note"]

    # 角色目录里现在应该带上了新规则类型
    listing = await api_client.get(base, headers=fixture.user_headers)
    assert listing.status_code == 200, listing.text
    data = listing.json()["data"]
    assert data["count"] == 1
    assert {item["rule_type"] for item in data["supported_types"]} >= {
        "require_limit_up_within"
    }

    # 重复新增同类型 → 409 rule.duplicate
    dup = await api_client.post(base, json=body, headers=fixture.user_headers)
    assert dup.status_code == 409
    assert "rule.duplicate" in dup.text

    # 停用 → 仍保留但 enabled=false
    patched = await api_client.patch(
        f"{base}/{rule['id']}", json={"enabled": False}, headers=fixture.user_headers
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["data"]["enabled"] is False

    # 撤销 → 列表为空
    removed = await api_client.delete(f"{base}/{rule['id']}", headers=fixture.user_headers)
    assert removed.status_code == 200, removed.text
    after = await api_client.get(base, headers=fixture.user_headers)
    assert after.json()["data"]["count"] == 0

    # 审计三类动作都有
    async with session_scope() as session:
        actions = (
            await session.execute(
                text(
                    "SELECT action FROM audit_log WHERE subject_type = 'trade_rule' "
                    "AND subject_id = :sid ORDER BY id"
                ),
                {"sid": str(rule["id"])},
            )
        ).scalars().all()
    assert actions == ["rule_add", "rule_update", "rule_remove"]


async def test_owner_rule_rejects_unbound_account(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    base = f"/api/v1/my/agents/{fixture.agent_id}/rules"
    response = await api_client.post(
        base,
        json={
            "rule_type": "require_limit_up_within",
            "params": {"account_ids": [str(uuid.uuid4())]},
        },
        headers=fixture.user_headers,
    )
    assert response.status_code == 422
    assert "rule.bad_account_scope" in response.text


async def test_owner_cannot_touch_agent_owned_rule(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    async with session_scope() as session:
        rule_id = int(
            (
                await session.execute(
                    text(
                        "INSERT INTO trade_rule (agent_id, rule_type, params, enabled, source, note) "
                        "VALUES (:a, 'stop_loss', '{\"pct\": 8}'::jsonb, true, 'agent', '复盘自设') RETURNING id"
                    ),
                    {"a": fixture.agent_id},
                )
            ).scalar_one()
        )
        await session.commit()
    base = f"/api/v1/my/agents/{fixture.agent_id}/rules"
    patched = await api_client.patch(
        f"{base}/{rule_id}", json={"enabled": False}, headers=fixture.user_headers
    )
    assert patched.status_code == 403
    assert "rule.source_readonly" in patched.text
    removed = await api_client.delete(f"{base}/{rule_id}", headers=fixture.user_headers)
    assert removed.status_code == 403
    assert "rule.source_readonly" in removed.text


async def test_other_user_gets_404_and_cannot_write(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    base = f"/api/v1/my/agents/{fixture.agent_id}/rules"
    response = await api_client.post(
        base,
        json={"rule_type": "require_limit_up_within", "params": {}},
        headers=fixture.other_headers,
    )
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# 账户上下文选股：owner / agent 入口自动套用已确认必要条件（真库真 app）
# ---------------------------------------------------------------------------

_AS_OF = date(2026, 12, 15)
_SCODES = ("609101", "609102", "609103")
_SENTINEL = "609199"


async def _seed_limit_up_history() -> None:
    from app.analysis.application.limit_up_history_query import trading_days_before

    all_days = trading_days_before(_AS_OF, 62)
    window = trading_days_before(_AS_OF, 60)
    hit_a = window[0]  # T-60：窗口最早一天收盘封板
    hit_b = all_days[0]  # T-61：窗口外一天，不命中
    listed_c = date(2026, 12, 1)
    trade_days = [*all_days, _AS_OF]
    async with session_scope() as session:
        for code, name, listed in [
            ("609101", "窗口内封板", date(2010, 1, 4)),
            ("609102", "窗口外封板", date(2010, 1, 4)),
            ("609103", "次新未知", listed_c),
        ]:
            await session.execute(
                text(
                    "INSERT INTO securities (code, name, market, is_st, listed_date, status, float_shares) "
                    "VALUES (:c, :n, '主板', false, :l, 'active', 1000000000)"
                ),
                {"c": code, "n": name, "l": listed},
            )
            for day in trade_days:
                if code == "609103" and day < listed_c:
                    continue
                await session.execute(
                    text(
                        "INSERT INTO kline_daily (code, trade_date, open, high, low, close, volume, amount, change_pct) "
                        "VALUES (:c, :d, 10, 11, 9.8, 10.5, 1000000, 20000000, 0.01)"
                    ),
                    {"c": code, "d": day},
                )
        # 每个窗口交易日都有一条全市场涨停池记录（采集完整），命中票各自另记封板日。
        for day in window:
            await session.execute(
                text(
                    "INSERT INTO zt_pool (code, trade_date, name, limit_days, seal_amount) "
                    "VALUES (:c, :d, '市场样本', 1, 0)"
                ),
                {"c": _SENTINEL, "d": day},
            )
        for code, day in (("609101", hit_a), ("609102", hit_b)):
            await session.execute(
                text(
                    "INSERT INTO zt_pool (code, trade_date, name, limit_days, seal_amount) "
                    "VALUES (:c, :d, '封板样本', 1, 1000000)"
                ),
                {"c": code, "d": day},
            )
        # 每个交易日都有 15:05 后完成的全量 pools 采集凭据，zt 写入数覆盖当日 zt_pool 行数。
        for day in trade_days:
            zt_written = (
                2
                if day in (hit_a, hit_b)
                else (1 if day in window else 0)
            )
            started = combine_cn(day, time(15, 5))
            finished = combine_cn(day, time(15, 10))
            await session.execute(
                text(
                    "INSERT INTO task_run (task_name, status, trigger, started_at, finished_at, duration_ms, result) "
                    "VALUES ('pools', 'ok', 'schedule', :st, :fin, 1000, CAST(:res AS jsonb))"
                ),
                {
                    "st": started,
                    "fin": finished,
                    "res": json.dumps(
                        {
                            "pools": {
                                "fact": {
                                    "trade_date": day.isoformat(),
                                    "written": {"zt": zt_written, "zb": 1, "dt": 0},
                                    "gaps": [],
                                },
                                "gap": None,
                                "evidence": "test",
                                "as_of": finished.isoformat(),
                            }
                        }
                    ),
                },
            )
        await session.commit()


async def _unseed_limit_up_history() -> None:
    from app.analysis.application.limit_up_history_query import trading_days_before

    all_days = trading_days_before(_AS_OF, 62)
    seeded_days = [*all_days, _AS_OF]
    async with session_scope() as session:
        await session.execute(
            text(
                "DELETE FROM task_run WHERE task_name = 'pools' "
                "AND result -> 'pools' -> 'fact' ->> 'trade_date' = ANY(:days)"
            ),
            {"days": [d.isoformat() for d in seeded_days]},
        )
        await session.execute(
            text("DELETE FROM zt_pool WHERE trade_date <= :d"),
            {"d": _AS_OF},
        )
        await session.execute(
            text("DELETE FROM kline_daily WHERE code = ANY(:codes)"),
            {"codes": list(_SCODES)},
        )
        await session.execute(
            text("DELETE FROM securities WHERE code = ANY(:codes)"),
            {"codes": list(_SCODES)},
        )
        await session.commit()


async def test_account_context_screen_applies_confirmed_rule_and_isolation(
    api_client: AsyncClient, fixture: Fixture
) -> None:
    await _seed_limit_up_history()
    query = {
        "include": ["limit_up_seal_60d"],
        "order_by": [{"field": "amount", "dir": "desc"}],
    }
    agent_headers = {**fixture.user_headers, "X-Arena-Agent": str(fixture.agent_id)}
    try:
        # 公开选股没有账户上下文，不带规则：三只票全部可见
        public = await api_client.post("/api/v1/analysis/screen/query", json=query)
        assert public.status_code == 200, public.text
        public_fact = public.json()["data"]["fact"]
        assert {item["code"] for item in public_fact["items"]} == set(_SCODES)
        assert "account_context" not in public_fact

        # owner 确认规则：第一次保存即生效，只作用于指定绑定账户
        rule_body = {
            "rule_type": "require_limit_up_within",
            "params": {"days": 60, "min_times": 1, "account_ids": [str(fixture.account_id)]},
            "note": "只做近60日有收盘涨停的票",
        }
        created = await api_client.post(
            f"/api/v1/my/agents/{fixture.agent_id}/rules",
            json=rule_body,
            headers=fixture.user_headers,
        )
        assert created.status_code == 200, created.text
        rule = created.json()["data"]

        # owner 入口：选出 A；B 完整无命中被排除，C 新股资料不足被排除
        owner_resp = await api_client.post(
            f"/api/v1/my/agents/{fixture.agent_id}/screen/query",
            json={"account_id": str(fixture.account_id), "query": query},
            headers=fixture.user_headers,
        )
        assert owner_resp.status_code == 200, owner_resp.text
        fact = owner_resp.json()["data"]["fact"]
        assert [item["code"] for item in fact["items"]] == ["609101"]
        context = fact["account_context"]
        assert {
            key: context[key]
            for key in ("agent_id", "account_id", "constraints_applied", "rule_ids")
        } == {
            "agent_id": str(fixture.agent_id),
            "account_id": str(fixture.account_id),
            "constraints_applied": 1,
            "rule_ids": [rule["id"]],
        }
        assert context["account_name"]
        assert fact["items"][0]["limit_up_history"]["status"] == "hit"
        assert fact["items"][0]["account_constraints"][0]["passed"] is True
        summary = fact["account_constraints"]["constraints"][0]
        assert summary["rule_id"] == rule["id"]
        assert summary["window"]["end"] == "2026-12-14"
        assert summary["hit"] == 1 and summary["complete_no_hit"] == 1 and summary["unknown"] == 1
        assert fact["account_constraints"]["excluded_count"] == 2

        # explain 给出具体原因与嵌套窗口起止日期
        explained = await api_client.post(
            f"/api/v1/my/agents/{fixture.agent_id}/screen/explain",
            json={"account_id": str(fixture.account_id), "query": query},
            headers=fixture.user_headers,
        )
        assert explained.status_code == 200, explained.text
        exp_fact = explained.json()["data"]["fact"]
        excluded = {item["code"]: item for item in exp_fact["excluded_by_account_constraints"]}
        assert excluded["609102"]["status"] == "complete_no_hit"
        assert excluded["609102"]["failure_reason"] == "not_met"
        assert excluded["609102"]["window_start"] == window_start_iso()
        assert excluded["609102"]["window_end"] == "2026-12-14"
        assert excluded["609103"]["status"] == "unknown"
        assert excluded["609103"]["failure_reason"] == "unverified"
        assert excluded["609103"]["insufficient_history"] is True
        assert excluded["609103"]["status"] == "unknown"
        assert excluded["609103"]["listed_date"] == "2026-12-01"

        # agent 入口（已绑定账户）与 owner 入口同口径
        agent_resp = await api_client.post(
            "/api/v1/analysis/screen/account/query",
            json={"account_id": str(fixture.account_id), "query": query},
            headers=agent_headers,
        )
        assert agent_resp.status_code == 200, agent_resp.text
        agent_fact = agent_resp.json()["data"]["fact"]
        assert [item["code"] for item in agent_fact["items"]] == ["609101"]
        assert agent_fact["account_context"]["rule_ids"] == [rule["id"]]

        # 跨 owner 隔离：其他用户看不到也查不了这个 agent 的账户选股
        other = await api_client.post(
            f"/api/v1/my/agents/{fixture.agent_id}/screen/query",
            json={"account_id": str(fixture.account_id), "query": query},
            headers=fixture.other_headers,
        )
        assert other.status_code == 404

        # 未绑定账户不能借用规则上下文
        unbound = await api_client.post(
            f"/api/v1/my/agents/{fixture.agent_id}/screen/query",
            json={"account_id": str(uuid.uuid4()), "query": query},
            headers=fixture.user_headers,
        )
        assert unbound.status_code == 404
        assert "binding.not_found" in unbound.text

        # 撤销后不生效、也不显示：公开式全量（3 只）且约束计数为 0
        removed = await api_client.delete(
            f"/api/v1/my/agents/{fixture.agent_id}/rules/{rule['id']}",
            headers=fixture.user_headers,
        )
        assert removed.status_code == 200, removed.text
        after = await api_client.post(
            f"/api/v1/my/agents/{fixture.agent_id}/screen/query",
            json={"account_id": str(fixture.account_id), "query": query},
            headers=fixture.user_headers,
        )
        assert after.status_code == 200, after.text
        after_fact = after.json()["data"]["fact"]
        assert {item["code"] for item in after_fact["items"]} == set(_SCODES)
        assert after_fact["account_context"]["constraints_applied"] == 0
        assert "account_constraints" not in after_fact
    finally:
        await _unseed_limit_up_history()


def window_start_iso() -> str:
    from app.analysis.application.limit_up_history_query import trading_days_before

    return trading_days_before(_AS_OF, 60)[0].isoformat()
