"""真库 + 真 app 端到端：正向选股约束 × 模拟买入 × 场景必取记忆（合成数据，隔离库）。

覆盖本片验收差距：
1. 同一组 A/B/C 在账户筛选与直接模拟买入/加仓/改单路径同口径；卖出/撤单不拦；
   禁用/撤销/解绑/重绑/编辑范围只作用声明的账户，不留下不明来源的约束。
2. 非 60 日核心提醒 + 检查习惯不依赖 agent 主动想起调用工具：进入选股与买入动作
   自动带出并实际复核，写入自动审计；普通记忆再多、索引截断也不影响；撤销后不复活；
   手动 memory_scene 端点不参与本用例（不算自动触发）；一次复盘不能自动升级硬约束。
3. owner 与 admin 两端都能看到最近一次复核结果（automatic/trigger 可区分）。
"""
from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient, Response
from sqlalchemy import text

from app.agent.api.admin_agent_routes import admin_agent_disciplines
from app.analysis.application.limit_up_history_query import trading_days_before
from app.core.config import settings
from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser
from app.main import app
from app.shared.infra.db import session_scope
from app.shared.kernel.jwt import encode_token
from app.shared.kernel.time import CN_TZ, combine_cn
from app.trading.application import orders as orders_module
from app.trading.domain.models import BookLevel, BookView, QuoteView
from tests.test_role_gate_db import GateFixture, _create, _drop

pytestmark = pytest.mark.asyncio(loop_scope="session")

_AS_OF = date(2026, 12, 15)
_FIXED_NOW = datetime(2026, 12, 15, 10, 0, tzinfo=CN_TZ)
_A, _B, _C, _SENTINEL = "609201", "609202", "609203", "609299"
_CODES = (_A, _B, _C)
_QUERY = {
    "include": ["limit_up_seal_60d"],
    "order_by": [{"field": "amount", "dir": "desc"}],
}


class E2EFixture(NamedTuple):
    gate: GateFixture
    account_id: uuid.UUID
    account2_id: uuid.UUID
    account3_id: uuid.UUID
    owner_headers: dict[str, str]
    agent_headers: dict[str, str]


def _owner_headers(gate: GateFixture) -> dict[str, str]:
    token, _exp = encode_token(
        subject=gate.owner_principal_id,
        claims={"uid": str(gate.owner_user_id), "name": "owner"},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
    )
    return {"Authorization": f"Bearer {token}"}


async def _create_fixture() -> E2EFixture:
    gate = await _create("memrule", kind="trading")
    async with session_scope() as session:
        extra: list[uuid.UUID] = []
        for idx in (2, 3):
            acc = (
                await session.execute(
                    text(
                        "INSERT INTO capital_account (principal_id, name, cash, withdrawable_cash) "
                        "VALUES (:p, :n, 100000, 100000) RETURNING id"
                    ),
                    {"p": gate.owner_principal_id, "n": f"模拟-{gate.role_name}-{idx}"},
                )
            ).scalar_one()
            extra.append(acc)
        await session.commit()
    owner_headers = _owner_headers(gate)
    agent_headers = {**owner_headers, "X-Arena-Agent": str(gate.agent_id)}
    return E2EFixture(
        gate=gate,
        account_id=gate.account_id,
        account2_id=extra[0],
        account3_id=extra[1],
        owner_headers=owner_headers,
        agent_headers=agent_headers,
    )


async def _cleanup_fixture(f: E2EFixture) -> None:
    accounts = [f.account_id, f.account2_id, f.account3_id]
    async with session_scope() as session:
        username = (
            await session.execute(
                text("SELECT username FROM user_account WHERE id = :u"),
                {"u": f.gate.owner_user_id},
            )
        ).scalar_one_or_none() or ""
        for table in ("oms_trade", "oms_ledger", "oms_order_trigger", "oms_order", "oms_position"):
            await session.execute(
                text(f"DELETE FROM {table} WHERE account_id = ANY(:accs)"), {"accs": accounts}
            )
        await session.execute(
            text(
                "DELETE FROM event WHERE payload->>'account_id' = ANY(:accs) "
                "OR payload->>'agent_id' = :aid"
            ),
            {"accs": [str(a) for a in accounts], "aid": str(f.gate.agent_id)},
        )
        await session.execute(
            text(
                "DELETE FROM audit_log WHERE detail->>'agent_id' = :aid "
                "OR actor_id::text = :agent_actor "
                "OR actor_id::text = :owner_actor "
                "OR actor_id::text = :username "
                "OR (subject_type = 'trade_rule' AND subject_id::text IN "
                "(SELECT id::text FROM trade_rule WHERE agent_id::text = :aid))"
            ),
            {
                "aid": str(f.gate.agent_id),
                "agent_actor": str(f.gate.agent_id),
                "owner_actor": str(f.gate.owner_user_id),
                "username": username,
            },
        )
        await session.execute(
            text("DELETE FROM agent_memory_file WHERE agent_id = :a"), {"a": f.gate.agent_id}
        )
        await session.execute(
            text("DELETE FROM trade_rule WHERE agent_id = :a"), {"a": f.gate.agent_id}
        )
        await session.execute(
            text("DELETE FROM agent_account_binding WHERE agent_id = :a"), {"a": f.gate.agent_id}
        )
        await session.execute(
            text("DELETE FROM capital_account WHERE id = ANY(:accs)"), {"accs": accounts}
        )
        await session.commit()
    await _drop(f.gate)


@pytest_asyncio.fixture(loop_scope="session")
async def fixture(api_client: AsyncClient) -> AsyncIterator[E2EFixture]:
    created = await _create_fixture()
    try:
        yield created
    finally:
        await _cleanup_fixture(created)


async def _seed_market() -> None:
    all_days = trading_days_before(_AS_OF, 62)
    window = trading_days_before(_AS_OF, 60)
    hit_a = window[0]  # T-60：窗口内封板
    hit_b = all_days[0]  # T-62：窗口外封板
    listed_c = date(2026, 12, 1)
    async with session_scope() as session:
        for code, name, listed in [
            (_A, "窗口内封板", date(2010, 1, 4)),
            (_B, "窗口外封板", date(2010, 1, 4)),
            (_C, "次新未知", listed_c),
        ]:
            await session.execute(
                text(
                    "INSERT INTO securities (code, name, market, is_st, listed_date, status, float_shares) "
                    "VALUES (:code, :name, 'SH', false, :listed, 'active', 100000000)"
                ),
                {"code": code, "name": name, "listed": listed},
            )
        for day in [*all_days, _AS_OF]:
            for code, listed in [(_A, date(2010, 1, 4)), (_B, date(2010, 1, 4)), (_C, listed_c)]:
                if day < listed:
                    continue
                await session.execute(
                    text(
                        "INSERT INTO kline_daily (code, trade_date, open, high, low, close, volume, amount) "
                        "VALUES (:code, :day, 10, 10.5, 9.9, 10, 100000, 1000000)"
                    ),
                    {"code": code, "day": day},
                )
        for day in window:
            await session.execute(
                text(
                    "INSERT INTO zt_pool (code, trade_date, name, price, change_pct) "
                    "VALUES (:code, :day, '填充', 10, 0.1)"
                ),
                {"code": _SENTINEL, "day": day},
            )
        for code, day in [(_A, hit_a), (_B, hit_b)]:
            await session.execute(
                text(
                    "INSERT INTO zt_pool (code, trade_date, name, price, change_pct) "
                    "VALUES (:code, :day, '命中', 10, 0.1)"
                ),
                {"code": code, "day": day},
            )
        # 每日全量写入凭据：task_run(pools, ok) 记录 zt 写入数，命中日多 1 行
        for day in window:
            written = 2 if day == hit_a else 1
            finished = combine_cn(day, time(15, 10))
            started = combine_cn(day, time(15, 5))
            payload = {
                "pools": {
                    "fact": {
                        "trade_date": day.isoformat(),
                        "written": {"zt": written, "zb": 1, "dt": 0},
                        "gaps": [],
                    },
                    "gap": None,
                    "evidence": "test",
                    "as_of": finished.isoformat(),
                }
            }
            await session.execute(
                text(
                    "INSERT INTO task_run (task_name, status, trigger, started_at, finished_at, result) "
                    "VALUES ('pools', 'ok', 'schedule', :started, :finished, CAST(:result AS jsonb))"
                ),
                {
                    "started": started,
                    "finished": finished,
                    "result": json.dumps(payload),
                },
            )
        await session.commit()


async def _unseed_market() -> None:
    all_days = trading_days_before(_AS_OF, 62)
    async with session_scope() as session:
        await session.execute(
            text(
                "DELETE FROM task_run WHERE task_name = 'pools' "
                "AND result->'pools'->'fact'->>'trade_date' = ANY(:days)"
            ),
            {"days": [d.isoformat() for d in all_days]},
        )
        await session.execute(
            text("DELETE FROM zt_pool WHERE code = ANY(:codes)"),
            {"codes": [_A, _B, _C, _SENTINEL]},
        )
        await session.execute(
            text("DELETE FROM kline_daily WHERE code = ANY(:codes)"), {"codes": list(_CODES)}
        )
        await session.execute(
            text("DELETE FROM securities WHERE code = ANY(:codes)"), {"codes": list(_CODES)}
        )
        await session.commit()


class _SyntheticMarket:
    """按代码返回固定合成盘口/行情（as_of 与冻结的订单时钟对齐，避免行情年龄误判）。"""

    def __init__(self, now: datetime) -> None:
        self._now = now

    async def quote(self, code: str) -> QuoteView:
        return QuoteView(
            code=code,
            name=code,
            price=Decimal("10.00"),
            prev_close=Decimal("10.00"),
            limit_up=Decimal("11.00"),
            limit_down=Decimal("9.00"),
            as_of=self._now,
            ingested_at=self._now,
            trade_date=self._now.date(),
        )

    async def quotes(self, codes: list[str]) -> dict[str, QuoteView]:
        return {code: await self.quote(code) for code in codes}

    async def book(self, code: str) -> BookView:
        return BookView(
            code=code,
            bids=(BookLevel(Decimal("9.99"), 500),),
            asks=(BookLevel(Decimal("10.00"), 1000), BookLevel(Decimal("10.01"), 1000)),
            ts=self._now,
            ingested_at=self._now,
            trade_date=self._now.date(),
            source="test",
        )


def _pin_clock(monkeypatch) -> None:
    real_order_window = orders_module.order_window
    monkeypatch.setattr(orders_module, "now_cn", lambda: _FIXED_NOW)
    monkeypatch.setattr(
        orders_module, "order_window", lambda now: real_order_window(_FIXED_NOW)
    )
    monkeypatch.setattr(settings, "matcher_force_session", True)
    monkeypatch.setattr(app.state.trading, "market", _SyntheticMarket(_FIXED_NOW))


async def _owner_screen(
    client: AsyncClient,
    f: E2EFixture,
    account_id: uuid.UUID,
    *,
    explain: bool = False,
) -> dict[str, Any]:
    suffix = "explain" if explain else "query"
    response = await client.post(
        f"/api/v1/my/agents/{f.gate.agent_id}/screen/{suffix}",
        json={"account_id": str(account_id), "query": _QUERY},
        headers=f.owner_headers,
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["fact"]


async def _agent_screen(
    client: AsyncClient,
    f: E2EFixture,
    account_id: uuid.UUID,
    *,
    explain: bool = False,
) -> Response:
    suffix = "explain" if explain else "query"
    return await client.post(
        f"/api/v1/analysis/screen/account/{suffix}",
        json={"account_id": str(account_id), "query": _QUERY},
        headers=f.agent_headers,
    )


def _ours(fact: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["code"]: item for item in fact.get("items") or [] if item.get("code") in _CODES}


def _order(
    client: AsyncClient,
    f: E2EFixture,
    *,
    code: str,
    side: str = "buy",
    price: float = 10.0,
    qty: int = 100,
    account_id: uuid.UUID | None = None,
) -> Any:
    body: dict[str, Any] = {
        "code": code,
        "side": side,
        "price": price,
        "qty": qty,
        "reason": "真库合成验收",
    }
    if account_id is not None:
        body["account_id"] = str(account_id)
    return client.post("/api/v1/order", json=body, headers=f.agent_headers)


async def _bind(client: AsyncClient, f: E2EFixture, account_id: uuid.UUID) -> None:
    resp = await client.post(
        f"/api/v1/my/agents/{f.gate.agent_id}/accounts",
        json={"account_id": str(account_id), "is_default": False},
        headers=f.owner_headers,
    )
    assert resp.status_code == 200, resp.text


async def _seed_position(account_id: uuid.UUID, code: str, qty: int = 100) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO oms_position (account_id, code, qty_total, qty_available, "
                "frozen_qty, cost_price, last_price) VALUES (:acc, :code, :q, :q, 0, 10, 10) "
                "ON CONFLICT (account_id, code) DO UPDATE SET qty_total = :q, qty_available = :q"
            ),
            {"acc": account_id, "code": code, "q": qty},
        )
        await session.commit()


def _admin() -> AdminPrincipal:
    return AdminPrincipal(
        user=AdminUser(
            id="admin-1",
            username="root",
            display_name="root",
            role="super_admin",
            status=AdminStatus.ACTIVE,
            failed_attempts=0,
            locked_until=None,
            must_change_password=False,
            last_login_at=None,
        ),
        role=AdminRole(name="super_admin", description=None, permissions=("*",)),
        session_id="s-1",
        permissions=("*",),
    )


async def _create_rule(
    client: AsyncClient, f: E2EFixture, account_ids: list[uuid.UUID]
) -> dict[str, Any]:
    response = await client.post(
        f"/api/v1/my/agents/{f.gate.agent_id}/rules",
        json={
            "rule_type": "require_limit_up_within",
            "params": {
                "days": 60,
                "min_times": 1,
                "account_ids": [str(a) for a in account_ids],
            },
            "note": "仅做近60个已结束交易日有收盘涨停的票",
        },
        headers=f.owner_headers,
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _audit_count(action: str, *, agent_id: uuid.UUID, automatic: bool | None = None) -> int:
    async with session_scope() as session:
        sql = (
            "SELECT count(*) FROM audit_log WHERE action = :action "
            "AND detail->>'agent_id' = :ai"
        )
        params: dict[str, Any] = {"action": action, "ai": str(agent_id)}
        if automatic is not None:
            sql += " AND (detail->>'automatic')::boolean = :auto"
            params["auto"] = automatic
        return int((await session.execute(text(sql), params)).scalar_one())


async def test_a12_fixture_sanity() -> None:
    """A12 口径常量自检：固定时点/代码/合成日期与窗口端点。"""
    window = trading_days_before(_AS_OF, 60)
    assert window[-1] == date(2026, 12, 14)
    assert _FIXED_NOW.date() == _AS_OF
    assert len(_CODES) == 3


async def test_account_screen_and_order_paths_share_requirement_and_scope(
    api_client: AsyncClient, fixture: E2EFixture, monkeypatch
) -> None:
    await _seed_market()
    _pin_clock(monkeypatch)
    f = fixture
    try:
        await _bind(api_client, f, f.account2_id)
        rule = await _create_rule(api_client, f, [f.account_id])
        base = f"/api/v1/my/agents/{f.gate.agent_id}/rules"

        # ---- 同一组 A/B/C：owner/agent 账户筛选一致，且只作用声明的账户 ----
        owner_fact = await _owner_screen(api_client, f, f.account_id)
        assert set(_ours(owner_fact)) == {_A}
        assert owner_fact["account_context"]["rule_ids"] == [rule["id"]]
        assert owner_fact["items"][0]["limit_up_history"]["status"] == "hit"
        assert owner_fact["items"][0]["account_constraints"][0]["passed"] is True
        agent_resp = await _agent_screen(api_client, f, f.account_id)
        assert agent_resp.status_code == 200, agent_resp.text
        agent_fact = agent_resp.json()["data"]["fact"]
        assert set(_ours(agent_fact)) == {_A}
        assert agent_fact["account_context"]["rule_ids"] == [rule["id"]]

        explained = await _owner_screen(api_client, f, f.account_id, explain=True)
        excluded = {
            item["code"]: item for item in explained.get("excluded_by_account_constraints") or []
        }
        assert excluded[_B]["failure_reason"] == "not_met"
        assert excluded[_B]["status"] == "complete_no_hit"
        assert excluded[_C]["failure_reason"] == "unverified"
        assert excluded[_C]["status"] == "unknown"

        # 第二个绑定账户未在规则范围：条件计数 0，A/B/C 都可见（不泄漏到其他账户）
        other_fact = await _owner_screen(api_client, f, f.account2_id)
        assert set(_ours(other_fact)) == set(_CODES)
        assert other_fact["account_context"]["constraints_applied"] == 0

        # ---- 直接模拟买入/加仓：与筛选同口径 ----
        buy_a = await _order(api_client, f, code=_A, account_id=f.account_id)
        assert buy_a.status_code == 200, buy_a.text
        add_a = await _order(api_client, f, code=_A, account_id=f.account_id)
        assert add_a.status_code == 200, add_a.text
        buy_b = await _order(api_client, f, code=_B, account_id=f.account_id)
        assert buy_b.status_code == 403, buy_b.text
        assert "rule.require_limit_up_within.not_met" in buy_b.text
        buy_c = await _order(api_client, f, code=_C, account_id=f.account_id)
        assert buy_c.status_code == 403, buy_c.text
        assert "rule.require_limit_up_within.unverified" in buy_c.text
        # 加仓（已有持仓再买 B）同样被拒；未受限账户买 B 放行
        await _seed_position(f.account_id, _B)
        add_b = await _order(api_client, f, code=_B, account_id=f.account_id)
        assert add_b.status_code == 403, add_b.text
        assert "rule.require_limit_up_within.not_met" in add_b.text
        buy_b_other = await _order(api_client, f, code=_B, account_id=f.account2_id)
        assert buy_b_other.status_code == 200, buy_b_other.text

        # ---- 卖出/撤单不拦 ----
        sell_b = await _order(api_client, f, code=_B, side="sell", account_id=f.account_id)
        assert sell_b.status_code == 200, sell_b.text
        assert "preparation" not in (sell_b.json()["data"]["fact"] or {})
        order_a_id = buy_a.json()["data"]["fact"]["id"]
        cancel_a = await api_client.post(
            f"/api/v1/order/{order_a_id}/cancel",
            json={"reason": "验收撤单"},
            headers=f.agent_headers,
        )
        assert cancel_a.status_code == 200, cancel_a.text
        cancel_all = await api_client.post(
            "/api/v1/order/cancel-all", json={}, headers=f.agent_headers
        )
        assert cancel_all.status_code == 200, cancel_all.text

        # ---- 改单：买单按新单口径复核；卖单/撤单不受约束 ----
        order_b_other_id = buy_b_other.json()["data"]["fact"]["id"]
        replaced_sell = await api_client.put(
            f"/api/v1/order/{order_b_other_id}",
            json={"price": 10.0, "qty": 100, "reason": "卖出改单"},
            headers=f.agent_headers,
        )
        assert replaced_sell.status_code == 200, replaced_sell.text
        # B 在未受限账户下单后，将 B 临时纳入规则范围再改单应拒绝
        buy_b_free = await _order(api_client, f, code=_B, account_id=f.account2_id)
        assert buy_b_free.status_code == 200, buy_b_free.text
        free_order_id = buy_b_free.json()["data"]["fact"]["id"]
        widen = await api_client.patch(
            f"{base}/{rule['id']}",
            json={
                "params": {
                    "days": 60,
                    "min_times": 1,
                    "account_ids": [str(f.account_id), str(f.account2_id)],
                }
            },
            headers=f.owner_headers,
        )
        assert widen.status_code == 200, widen.text
        replaced_blocked = await api_client.put(
            f"/api/v1/order/{free_order_id}",
            json={"price": 10.0, "qty": 200, "reason": "改单加量"},
            headers=f.agent_headers,
        )
        assert replaced_blocked.status_code == 403, replaced_blocked.text
        assert "rule.require_limit_up_within.not_met" in replaced_blocked.text
        # 改回单账户范围，编辑即移除旧范围：acc2 不再受限，且不会意外扩大
        narrow = await api_client.patch(
            f"{base}/{rule['id']}",
            json={"params": {"days": 60, "min_times": 1, "account_ids": [str(f.account_id)]}},
            headers=f.owner_headers,
        )
        assert narrow.status_code == 200, narrow.text
        assert (await _owner_screen(api_client, f, f.account2_id))["account_context"][
            "constraints_applied"
        ] == 0
        replaced_ok = await api_client.put(
            f"/api/v1/order/{free_order_id}",
            json={"price": 10.0, "qty": 200, "reason": "改单加量"},
            headers=f.agent_headers,
        )
        assert replaced_ok.status_code == 200, replaced_ok.text

        # ---- 停用/启用 ----
        disabled = await api_client.patch(
            f"{base}/{rule['id']}", json={"enabled": False}, headers=f.owner_headers
        )
        assert disabled.status_code == 200, disabled.text
        assert (await _order(api_client, f, code=_B, account_id=f.account_id)).status_code == 200
        assert (await _owner_screen(api_client, f, f.account_id))["account_context"][
            "constraints_applied"
        ] == 0
        enabled = await api_client.patch(
            f"{base}/{rule['id']}", json={"enabled": True}, headers=f.owner_headers
        )
        assert enabled.status_code == 200, enabled.text
        assert (await _order(api_client, f, code=_B, account_id=f.account_id)).status_code == 403

        # ---- 解绑/重绑：历史可见、当前作用明确、不串账户 ----
        moved = await api_client.patch(
            f"{base}/{rule['id']}",
            json={"params": {"days": 60, "min_times": 1, "account_ids": [str(f.account2_id)]}},
            headers=f.owner_headers,
        )
        assert moved.status_code == 200, moved.text
        unbind = await api_client.delete(
            f"/api/v1/my/agents/{f.gate.agent_id}/accounts/{f.account2_id}",
            headers=f.owner_headers,
        )
        assert unbind.status_code == 200, unbind.text
        listed_rules = await api_client.get(base, headers=f.owner_headers)
        rule_now = {r["id"]: r for r in listed_rules.json()["data"]["rules"]}[rule["id"]]
        assert rule_now["params"]["account_ids"] == [str(f.account2_id)]
        listed_accounts = await api_client.get(
            f"/api/v1/my/agents/{f.gate.agent_id}/accounts", headers=f.owner_headers
        )
        now_bound = {str(item["account_id"]) for item in listed_accounts.json()["data"]["items"]}
        assert str(f.account2_id) not in now_bound
        assert str(f.account_id) in now_bound
        unbound_screen = await api_client.post(
            f"/api/v1/my/agents/{f.gate.agent_id}/screen/query",
            json={"account_id": str(f.account2_id), "query": _QUERY},
            headers=f.owner_headers,
        )
        assert unbound_screen.status_code == 404
        assert "binding.not_found" in unbound_screen.text
        # 未在规则范围的新绑定账户不受约束
        await _bind(api_client, f, f.account3_id)
        assert (await _owner_screen(api_client, f, f.account3_id))["account_context"][
            "constraints_applied"
        ] == 0
        assert (await _order(api_client, f, code=_B, account_id=f.account3_id)).status_code == 200
        # 重绑 acc2 后仅 acc2 恢复受约束
        await _bind(api_client, f, f.account2_id)
        assert (await _owner_screen(api_client, f, f.account2_id))["account_context"][
            "constraints_applied"
        ] == 1
        assert (await _order(api_client, f, code=_B, account_id=f.account2_id)).status_code == 403
        assert (await _order(api_client, f, code=_B, account_id=f.account3_id)).status_code == 200

        # ---- 撤销规则：不复活、不残留 ----
        removed = await api_client.delete(f"{base}/{rule['id']}", headers=f.owner_headers)
        assert removed.status_code == 200, removed.text
        assert (await _owner_screen(api_client, f, f.account2_id))["account_context"][
            "constraints_applied"
        ] == 0
        assert (await _order(api_client, f, code=_B, account_id=f.account2_id)).status_code == 200
    finally:
        await _unseed_market()


async def test_core_reminder_and_check_habit_run_automatically_and_are_visible(
    api_client: AsyncClient, fixture: E2EFixture, monkeypatch
) -> None:
    await _seed_market()
    _pin_clock(monkeypatch)
    f = fixture
    owner_base = f"/api/v1/my/agents/{f.gate.agent_id}/disciplines"
    try:
        # 模拟普通记忆索引截断：大量普通笔记 + 无锚点的 MEMORY.md；提醒/习惯只存在纪律文件
        async with session_scope() as session:
            notes = [
                {
                    "path": f"memory/notes/note-{i:02d}.md",
                    "content": f"# 普通笔记 {i}\n\n与本次核心提醒无关的日常记录。",
                }
                for i in range(1, 31)
            ]
            notes.append(
                {"path": "MEMORY.md", "content": "# 普通记忆索引\n\n## 常驻\n\n- 不相关旧条目\n"}
            )
            for note in notes:
                content = note["content"]
                await session.execute(
                    text(
                        "INSERT INTO agent_memory_file "
                        "(agent_id, path, content, sha256, version, size) "
                        "VALUES (:a, :p, :c, :sha, 1, :size)"
                    ),
                    {
                        "a": f.gate.agent_id,
                        "p": note["path"],
                        "c": content,
                        "sha": "0" * 64,
                        "size": len(content.encode("utf-8")),
                    },
                )
            await session.commit()

        # owner 维护：一条非 60 日判断的核心提醒 + 一条选股/买入检查习惯（未调手动 scene）
        for body in [
            {
                "id": "d-core-open",
                "kind": "core_reminder",
                "title": "开盘不追秒板（核心提醒）",
                "scenes": ["screen", "buy"],
                "reason": "用户此前明确提醒：开盘前五分钟不追已经秒板的票",
                "counterexample": "非硬限制，仅提醒；不阻止下单",
                "evidence": ["用户口述 2026-12-10"],
            },
            {
                "id": "d-habit-limit",
                "kind": "check_habit",
                "title": "选股与买入前检查近60日是否收盘涨停",
                "scenes": ["screen", "buy"],
                "reason": "复盘发现追高弱股亏损，先做检查留证据，是否成为禁令由 owner 决定",
                "counterexample": "一次亏损不自动升级为硬约束",
                "evidence": ["合成复盘 2026-12-12"],
                "check": "limit_up_seal_within",
                "check_params": {"days": 60, "min_times": 1},
            },
        ]:
            created = await api_client.post(owner_base, json=body, headers=f.owner_headers)
            assert created.status_code == 200, created.text

        # 仅开启检查习惯与核心提醒，不开启任何硬规则（60 日只是示例条件，不是默认规则）
        async with session_scope() as session:
            rule_count_before = int(
                (
                    await session.execute(
                        text("SELECT count(*) FROM trade_rule WHERE agent_id = :a"),
                        {"a": f.gate.agent_id},
                    )
                ).scalar_one()
            )
        assert rule_count_before == 0

        # 不传 account_id 的通用选股也按 Agent scope 自动准备（不再依赖模型先调 memory_scene）
        before_scene_audit = await _audit_count(
            "memory.scene_prepare", agent_id=f.gate.agent_id, automatic=True
        )
        generic = await api_client.post(
            "/api/v1/analysis/screen/agent/query", json={"query": _QUERY}, headers=f.agent_headers
        )
        assert generic.status_code == 200, generic.text
        generic_fact = generic.json()["data"]["fact"]
        generic_scene = generic_fact["scene_memory"]
        assert "开盘不追秒板（核心提醒）" in generic_scene["reminders"]
        async with session_scope() as session:
            latest_detail = (
                await session.execute(
                    text(
                        "SELECT detail FROM audit_log WHERE action = 'memory.scene_prepare' "
                        "AND detail->>'agent_id' = :a ORDER BY id DESC LIMIT 1"
                    ),
                    {"a": str(f.gate.agent_id)},
                )
            ).scalar_one()
        assert latest_detail["trigger"] == "screen.generic"
        assert latest_detail["automatic"] is True
        assert set(_ours(generic_fact)) == set(_CODES)
        assert (
            await _audit_count("memory.scene_prepare", agent_id=f.gate.agent_id, automatic=True)
            == before_scene_audit + 1
        )
        # 公开演示路由仍然不带身份，不注入任何 agent 的记忆
        public = await api_client.post("/api/v1/analysis/screen/query", json=_QUERY)
        assert public.status_code == 200, public.text
        assert "scene_memory" not in public.json()["data"]["fact"]

        # 不调用 /memory/scene：直接进入账户上下文选股 → 第一份候选返回前已自动带出提醒并批量复核
        fact = await _owner_screen(api_client, f, f.account_id)
        scene = fact["scene_memory"]
        assert "开盘不追秒板（核心提醒）" in scene["reminders"]
        checks = {entry["item_id"]: entry for entry in scene["checks"]}
        results = {r["code"]: r["status"] for r in checks["d-habit-limit"]["results"]}
        assert results[_A] == "hit"
        assert results[_B] == "complete_no_hit"
        assert results[_C] == "unknown"
        # 没有硬规则时提醒/检查不改变选股结果
        assert set(_ours(fact)) == set(_CODES)
        assert (
            await _audit_count("memory.scene_prepare", agent_id=f.gate.agent_id, automatic=True)
            == before_scene_audit + 2
        )

        # agent 入口同样自动带出并记录
        agent_resp = await _agent_screen(api_client, f, f.account_id)
        assert agent_resp.status_code == 200, agent_resp.text
        agent_scene = agent_resp.json()["data"]["fact"]["scene_memory"]
        assert "开盘不追秒板（核心提醒）" in agent_scene["reminders"]
        assert {
            r["code"]: r["status"]
            for r in {c["item_id"]: c for c in agent_scene["checks"]}["d-habit-limit"]["results"]
        } == results

        # 买入动作：不依赖调用 memory_scene，自动带出提醒与实际复核（提醒不拦单）
        buy_b = await _order(api_client, f, code=_B, account_id=f.account_id)
        assert buy_b.status_code == 200, buy_b.text
        prep = buy_b.json()["data"]["fact"]["preparation"]
        assert "开盘不追秒板（核心提醒）" in prep["reminders"]
        assert prep["checks"][0]["item_id"] == "d-habit-limit"
        assert prep["checks"][0]["code"] == _B
        assert prep["checks"][0]["status"] == "complete_no_hit"
        assert prep["checks"][0]["reason"]
        # 买入写自动审计（不经手动 scene）
        async with session_scope() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT detail FROM audit_log WHERE action = 'memory.prepare_check' "
                        "AND detail->>'agent_id' = :a ORDER BY id DESC LIMIT 1"
                    ),
                    {"a": str(f.gate.agent_id)},
                )
            ).scalar_one()
        assert row["automatic"] is True
        assert row["trigger"] == "buy"
        assert row["preparation"]["checks"][0]["status"] == "complete_no_hit"

        # owner 端：纪律列表合并最近复核（来自自动审计，无需手动触发）
        owner_view = await api_client.get(owner_base, headers=f.owner_headers)
        assert owner_view.status_code == 200, owner_view.text
        items = {it["id"]: it for it in owner_view.json()["data"]["items"]}
        habit_checks = items["d-habit-limit"]["recent_checks"]
        assert habit_checks, "owner 端应看到检查习惯最近复核结果"
        assert any(c["scene"] == "buy" and c["code"] == _B for c in habit_checks)
        assert any(c["scene"] == "screen" and c["code"] == _A for c in habit_checks)
        assert all(
            c["automatic"] is True
            and c["trigger"] in ("automatic", "buy", "screen.generic")
            for c in habit_checks
        )
        assert any(c["status"] == "complete_no_hit" and c["reason"] for c in habit_checks)

        # admin 端：只读诊断展示范围/出处/最近复核，不泄露对话内容
        envelope = await admin_agent_disciplines(_admin(), f.gate.agent_id)
        data = envelope["data"]
        admin_items = {it["id"]: it for it in data["items"]}
        assert admin_items["d-core-open"]["kind"] == "core_reminder"
        assert admin_items["d-core-open"]["scenes"] == ["screen", "buy"]
        assert admin_items["d-core-open"]["rule"] is None
        admin_checks = admin_items["d-habit-limit"]["recent_checks"]
        assert any(c["scene"] == "buy" and c["code"] == _B for c in admin_checks)
        assert all(c["automatic"] is True for c in admin_checks)
        assert "content" not in admin_items["d-habit-limit"]
        assert "messages" not in admin_items["d-core-open"]

        # 真实 MCP 工具入口（不是直接打 REST）：同一工具调用返回里就带自动准备的事实，
        # 通用/账户两条入口都覆盖；不额外调用模型，也不多出一轮。
        from app.agent.api import mcp_server

        async def request_as_agent(method: str, path: str, **kwargs):
            response = await api_client.request(
                method, path, headers=f.agent_headers, **kwargs
            )
            response.raise_for_status()
            return response.json()["data"]

        with monkeypatch.context() as patch:
            patch.setattr(mcp_server, "_request", request_as_agent)
            generic_mcp = await mcp_server.server.call_tool("screen_query", {"query": _QUERY})
            generic_mcp_fact = generic_mcp.structured_content["fact"]
            assert "开盘不追秒板（核心提醒）" in generic_mcp_fact["scene_memory"]["reminders"]
            assert {
                r["code"]: r["status"]
                for r in {
                    c["item_id"]: c for c in generic_mcp_fact["scene_memory"]["checks"]
                }["d-habit-limit"]["results"]
            }[_C] == "unknown"

            account_mcp = await mcp_server.server.call_tool(
                "screen_query",
                {"query": _QUERY, "account_id": str(f.account_id)},
            )
            account_mcp_fact = account_mcp.structured_content["fact"]
            assert "开盘不追秒板（核心提醒）" in account_mcp_fact["scene_memory"]["reminders"]
            assert {
                r["code"]: r["status"]
                for r in {
                    c["item_id"]: c for c in account_mcp_fact["scene_memory"]["checks"]
                }["d-habit-limit"]["results"]
            } == results

        # 一次复盘/口头建议不能自动变成硬约束：agent 提议 active_constraint 被拒，不产生 trade_rule
        cannot = await api_client.post(
            f"/api/v1/agents/{f.gate.agent_id}/memory/disciplines/proposals",
            json={
                "id": "d-review-force",
                "kind": "active_constraint",
                "title": "复盘后自动禁令",
                "scenes": ["buy"],
                "reason": "一次亏损",
            },
            headers=f.agent_headers,
        )
        assert cannot.status_code == 422
        async with session_scope() as session:
            rule_count = int(
                (
                    await session.execute(
                        text("SELECT count(*) FROM trade_rule WHERE agent_id = :a"),
                        {"a": f.gate.agent_id},
                    )
                ).scalar_one()
            )
        assert rule_count == 0
        # agent 提议普通检查习惯仍不是硬约束，不拦买 B
        proposed = await api_client.post(
            f"/api/v1/agents/{f.gate.agent_id}/memory/disciplines/proposals",
            json={
                "id": "d-review-habit",
                "kind": "check_habit",
                "title": "复盘建议：继续观察",
                "scenes": ["buy"],
                "reason": "亏损后先提醒",
                "counterexample": "不能自动升级为禁令",
                "evidence": ["合成复盘"],
                "check": "limit_up_seal_within",
                "check_params": {"days": 60, "min_times": 1},
            },
            headers=f.agent_headers,
        )
        assert proposed.status_code == 200, proposed.text
        assert proposed.json()["data"]["fact"]["source"] == "review"
        assert proposed.json()["data"]["fact"]["confirmed_by"] is None
        assert (await _order(api_client, f, code=_B, account_id=f.account_id)).status_code == 200

        # 撤销：不再显示生效、不再自动触发，旧提议不能复活
        audit_before_withdraw = await _audit_count(
            "memory.scene_prepare", agent_id=f.gate.agent_id, automatic=True
        )
        for item_id in ("d-core-open", "d-habit-limit", "d-review-habit"):
            deleted = await api_client.delete(f"{owner_base}/{item_id}", headers=f.owner_headers)
            assert deleted.status_code == 200, deleted.text
        after_fact = await _owner_screen(api_client, f, f.account_id)
        assert after_fact["scene_memory"]["reminders"] == []
        assert after_fact["scene_memory"]["checks"] == []
        assert (
            await _audit_count("memory.scene_prepare", agent_id=f.gate.agent_id, automatic=True)
            == audit_before_withdraw
        )
        after_buy = await _order(api_client, f, code=_B, account_id=f.account_id)
        assert after_buy.status_code == 200, after_buy.text
        after_prep = after_buy.json()["data"]["fact"].get("preparation") or {}
        assert after_prep.get("reminders", []) == []
        assert after_prep.get("checks", []) == []
        resurrect = await api_client.post(
            f"/api/v1/agents/{f.gate.agent_id}/memory/disciplines/proposals",
            json={
                "id": "d-habit-limit",
                "kind": "check_habit",
                "title": "试图复活",
                "scenes": ["screen", "buy"],
                "reason": "旧笔记",
                "check": "limit_up_seal_within",
                "check_params": {"days": 60, "min_times": 1},
            },
            headers=f.agent_headers,
        )
        assert resurrect.status_code == 403, resurrect.text
        assert "discipline.withdrawn_locked" in resurrect.text
    finally:
        await _unseed_market()
