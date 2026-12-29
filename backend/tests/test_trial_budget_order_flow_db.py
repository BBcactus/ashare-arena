"""评审缺陷回归：试验预算 × 真实下单/撮合/成交重算闭环（真 ASGI + 真库）。

覆盖：
- POST /order 带 trial_budget_id：既有风控 → 守卫 → 入队归属 → 撮合成交 → trial_budget_trade 分片；
- 混合持仓（账户已有非试验低成本仓）卖出按试验自身成本算已实现，不用账户全仓均价；
- 无归属普通卖单按 FIFO 分配给未平仓试验，漏记卖出不会留下幽灵持仓；
- 达累计亏损上限只自动停用该试验（exhausted + 具体 reason_code），后续试验买单被拒、状态幂等；
- 暂停试验同一事务撤销该试验全部在途未成交买单并释放冻结资金（账户其它交易不受影响）。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.main import app
from app.marketdata.infrastructure.models import Security as SecurityRow
from app.shared.infra.db import session_scope
from app.shared.kernel.jwt import encode_token
from app.shared.kernel.time import CN_TZ
from app.strategy.infrastructure.trial_budget_guard import SqlTrialBudgetGuard
from app.trading.application import orders as orders_module
from app.trading.application.matching import OrderMatcher
from app.trading.domain.models import BookLevel, BookView, QuoteView
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_role_gate_db import GateFixture, _create, _drop

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

CODE = "600000"


class _FreshFakeMarket:
    def __init__(self, price: Decimal, bid_qty: int = 5000, ask_qty: int = 5000) -> None:
        self.price = price
        self.bid_qty = bid_qty
        self.ask_qty = ask_qty
        now = datetime.now(CN_TZ)
        prev = Decimal("10.00")
        self.quote_view = QuoteView(
            code=CODE,
            name="浦发银行",
            price=price,
            prev_close=prev,
            limit_up=Decimal("11.00"),
            limit_down=Decimal("9.00"),
            as_of=now,
            ingested_at=now,
            trade_date=now.date(),
        )
        self.book_view = BookView(
            code=CODE,
            bids=(BookLevel(price, bid_qty), BookLevel(price - Decimal("0.01"), 5000)),
            asks=(BookLevel(price, ask_qty), BookLevel(price + Decimal("0.01"), 5000)),
            ts=now,
            ingested_at=now,
            trade_date=now.date(),
            source="test",
        )

    async def quote_for(self, code: str) -> QuoteView:
        return self.quote_view

    async def quote(self, code: str) -> QuoteView:
        return self.quote_view

    async def book(self, code: str) -> BookView:
        return self.book_view

    async def quotes(self, codes: list[str]) -> dict[str, QuoteView]:
        return {c: self.quote_view for c in codes}


def _headers(fixture: GateFixture) -> dict[str, str]:
    token, _ = encode_token(
        subject=fixture.owner_principal_id,
        claims={"uid": str(fixture.owner_user_id), "name": "owner"},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
    )
    return {"Authorization": f"Bearer {token}", "X-Arena-Agent": str(fixture.agent_id)}


def _pin_session(monkeypatch: pytest.MonkeyPatch) -> None:
    real_order_window = orders_module.order_window
    fixed_now = datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)
    monkeypatch.setattr(orders_module, "order_window", lambda now: real_order_window(fixed_now))
    monkeypatch.setattr(settings, "matcher_force_session", True)


@asynccontextmanager
async def _matcher_scope() -> AsyncIterator[SqlTradingRepository]:
    async with session_scope() as session:
        yield SqlTradingRepository(session, trial_guard=SqlTrialBudgetGuard(session))


def _matcher(market: _FreshFakeMarket) -> OrderMatcher:
    return OrderMatcher(
        repo_scope=_matcher_scope,
        market=market,  # type: ignore[arg-type]
        settings=settings,
        calendar=None,
    )


async def _security_exists() -> bool:
    async with session_scope() as session:
        return bool(
            (
                await session.execute(
                    text("SELECT 1 FROM securities WHERE code = :c"), {"c": CODE}
                )
            ).scalar_one_or_none()
        )


async def _seed_security() -> None:
    if await _security_exists():
        return
    async with session_scope() as session:
        session.add(SecurityRow(code=CODE, name="浦发银行", market="SH", board="main"))
        await session.commit()


async def _create_playbook(api_client: AsyncClient, fixture: GateFixture) -> str:
    key = f"tb_{uuid.uuid4().hex[:10]}"
    resp = await api_client.post(
        "/api/v1/strategy/playbooks",
        headers=_headers(fixture),
        json={
            "key": key,
            "name": "试验打法",
            "template": {"mode": "daban", "sizing_pct": 20, "stop_loss_pct": -5},
        },
    )
    assert resp.status_code == 200, resp.text
    return key


async def _create_budget(
    api_client: AsyncClient, fixture: GateFixture, key: str, **extra: Any
) -> int:
    payload = {
        "account_id": str(fixture.account_id),
        "playbook_key": key,
        "name": "试验小仓",
        "max_loss_per_trade": 20000,
        "max_cumulative_loss": 10,
        "max_trades_total": 10,
        "max_position_pct": 0.8,
    }
    payload.update(extra)
    resp = await api_client.post(
        "/api/v1/strategy/trial-budgets", headers=_headers(fixture), json=payload
    )
    assert resp.status_code == 200, resp.text
    bid = resp.json()["data"]["fact"]["budget"]["id"]
    return int(bid)


async def _seed_legacy_position(fixture: GateFixture, qty: int = 1000) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO oms_position "
                "(account_id, code, qty_total, qty_available, frozen_qty, cost_price, last_price) "
                "VALUES (:aid, :code, :qty, :qty, 0, 5.0000, 10.000)"
            ),
            {"aid": fixture.account_id, "code": CODE, "qty": qty},
        )
        await session.commit()


async def _load_order(order_id: int) -> Any:
    async with session_scope() as session:
        order = await SqlTradingRepository(session).get_order(order_id)
    assert order is not None
    return order


async def _fetch_order_by_key(key: str) -> dict[str, Any]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text("SELECT * FROM oms_order WHERE idempotency_key = :k"), {"k": key}
            )
        ).mappings().one()
    return dict(row)


async def _place(
    api_client: AsyncClient,
    fixture: GateFixture,
    *,
    side: str,
    price: float,
    qty: int,
    key: str,
    trial_budget_id: int | None = None,
) -> Any:
    body: dict[str, Any] = {
        "code": CODE,
        "side": side,
        "price": price,
        "qty": qty,
        "reason": "试验链路测试",
        "idempotency_key": key,
    }
    if trial_budget_id is not None:
        body["trial_budget_id"] = trial_budget_id
    return await api_client.post("/api/v1/order", headers=_headers(fixture), json=body)


async def _account_state(account_id: uuid.UUID) -> dict[str, Any]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "SELECT cash, frozen_cash FROM capital_account WHERE id = :id"
                ),
                {"id": account_id},
            )
        ).mappings().one()
        return {"cash": row["cash"], "frozen_cash": row["frozen_cash"]}


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def trading_agent(api_client: AsyncClient) -> AsyncIterator[GateFixture]:
    created = await _create("trialkey", kind="trading")
    try:
        yield created
    finally:
        async with session_scope() as session:
            for sql, params in [
                (
                    "DELETE FROM trial_budget_trade WHERE account_id = :aid",
                    {"aid": created.account_id},
                ),
                (
                    (
                        "DELETE FROM trial_budget_event WHERE budget_id IN "
                        "(SELECT id FROM trial_budget WHERE account_id = :aid)"
                    ),
                    {"aid": created.account_id},
                ),
                (
                    "DELETE FROM trial_budget WHERE account_id = :aid",
                    {"aid": created.account_id},
                ),
                (
                    (
                        "DELETE FROM audit_log WHERE subject_type = 'trial_budget' "
                        "AND subject_id IN (SELECT id::text FROM trial_budget WHERE account_id = :aid)"
                    ),
                    {"aid": created.account_id},
                ),
                ("DELETE FROM oms_ledger WHERE account_id = :aid", {"aid": created.account_id}),
                ("DELETE FROM oms_trade WHERE account_id = :aid", {"aid": created.account_id}),
                ("DELETE FROM oms_order_trigger WHERE account_id = :aid", {"aid": created.account_id}),
                ("DELETE FROM oms_order_reject WHERE account_id = :aid", {"aid": created.account_id}),
                ("DELETE FROM oms_order WHERE account_id = :aid", {"aid": created.account_id}),
                ("DELETE FROM oms_position WHERE account_id = :aid", {"aid": created.account_id}),
                (
                    (
                        "DELETE FROM audit_log WHERE actor_id = :aid AND action IN "
                        "('place_order','replace_order')"
                    ),
                    {"aid": str(created.agent_id)},
                ),
                (
                    "DELETE FROM event WHERE payload->>'agent_id' = :aid",
                    {"aid": str(created.agent_id)},
                ),
            ]:
                await session.execute(text(sql), params)
            await session.commit()
        await _drop(created)


async def test_trial_order_flow_mixed_position_and_unattributed_sell_auto_stops(
    api_client: AsyncClient, trading_agent: GateFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_session(monkeypatch)
    await _seed_security()
    market = _FreshFakeMarket(Decimal("10.00"))
    monkeypatch.setattr(app.state.trading, "market", market)
    key = await _create_playbook(api_client, trading_agent)
    bid = await _create_budget(api_client, trading_agent, key)
    # 账户里已有一笔成本 5.00 的非试验老仓：试验已实现不能拿它当成本
    await _seed_legacy_position(trading_agent, qty=1000)

    buy_resp = await _place(
        api_client,
        trading_agent,
        side="buy",
        price=10.0,
        qty=1000,
        key=f"tb-buy-{uuid.uuid4().hex[:8]}",
        trial_budget_id=bid,
    )
    assert buy_resp.status_code == 200, buy_resp.text
    # 通过响应/库确认归属写入订单
    order_resp_fact = buy_resp.json()["data"]["fact"]
    buy_order_id = order_resp_fact["id"]
    assert order_resp_fact["trial_budget_id"] == bid
    assert order_resp_fact["playbook_key"] == key
    assert order_resp_fact["playbook_version"] == 1

    from app.trading.application.matching import MatchSummary

    matcher = _matcher(market)
    summary = MatchSummary()
    await matcher._apply(
        order=await _load_order(buy_order_id),
        quote=market.quote_view,
        book=market.book_view,
        now=market.quote_view.as_of,
        summary=summary,
    )

    async with session_scope() as session:
        buy_trade = (
            await session.execute(
                text(
                    "SELECT t.id, t.qty, t.price, t.fee, tb.budget_id, tb.side, tb.qty AS tq, "
                    "tb.cost_basis_removed, tb.realized_pnl "
                    "FROM oms_trade t JOIN trial_budget_trade tb ON tb.trade_id = t.id "
                    "WHERE t.account_id = :aid AND t.side = 'buy'"
                ),
                {"aid": trading_agent.account_id},
            )
        ).mappings().all()
    assert len(buy_trade) == 1
    assert buy_trade[0]["budget_id"] == bid
    assert buy_trade[0]["side"] == "buy"
    assert buy_trade[0]["tq"] == 1000
    assert buy_trade[0]["realized_pnl"] == Decimal("0.00")

    # 普通卖单不带 trial_budget_id：按未平仓试验 FIFO 归属给试验；
    # 试验成本 = 1000*10 + 买入费 ~10006.10；卖 1000@10 - 卖出费 ~9990 -> 亏 ~16.2 > 10
    sell_key = f"tb-sell-{uuid.uuid4().hex[:8]}"
    sell_resp = await _place(
        api_client,
        trading_agent,
        side="sell",
        price=10.0,
        qty=1000,
        key=sell_key,
    )
    assert sell_resp.status_code == 200, sell_resp.text
    sell_order_id = sell_resp.json()["data"]["fact"]["id"]

    matcher2 = _matcher(market)
    summary2 = MatchSummary()
    await matcher2._apply(
        order=await _load_order(sell_order_id),
        quote=market.quote_view,
        book=market.book_view,
        now=market.quote_view.as_of,
        summary=summary2,
    )

    async with session_scope() as session:
        alloc = (
            await session.execute(
                text(
                    "SELECT side, qty, amount, fee, cost_basis_removed, realized_pnl "
                    "FROM trial_budget_trade WHERE budget_id = :b ORDER BY id"
                ),
                {"b": bid},
            )
        ).mappings().all()
        status = (
            await session.execute(
                text(
                    "SELECT status, status_reason, trigger_evidence FROM trial_budget WHERE id = :b"
                ),
                {"b": bid},
            )
        ).mappings().one()
    assert [a["side"] for a in alloc] == ["buy", "sell"]
    sell_alloc = alloc[1]
    assert sell_alloc["qty"] == 1000
    realized = sell_alloc["realized_pnl"]
    # 若误用账户全仓均价 ~7.5，这里会是正的 ~+2400；试验口径必须是负 ~-16.x
    assert Decimal(-30) < realized < Decimal(-10), realized
    assert status["status"] == "exhausted"
    assert status["trigger_evidence"]["reason_code"] == "cumulative_loss_limit"
    assert "累计" in status["status_reason"]

    # 停用后：再下试验买单被拒（具体原因码，不是笼统 exhausted），且不产生新订单/成交
    rejected = await _place(
        api_client,
        trading_agent,
        side="buy",
        price=10.0,
        qty=100,
        key=f"tb-buy-after-{uuid.uuid4().hex[:8]}",
        trial_budget_id=bid,
    )
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["data"]["code"] == "strategy.trial_budget.cumulative_loss_limit"

    # 详情指标：无幽灵持仓、已实现与累计亏损一致、涨跌停/其它正常交易不受影响
    detail = await api_client.get(
        f"/api/v1/strategy/trial-budgets/{bid}", headers=_headers(trading_agent)
    )
    assert detail.status_code == 200, detail.text
    metrics = detail.json()["data"]["fact"]["metrics"]
    assert metrics["trade_count"] == 2
    assert metrics["closed_trades"] == 1
    assert metrics["open_positions"] == []
    assert metrics["open_exposure"] == pytest.approx(0.0)
    assert metrics["realized_pnl"] == pytest.approx(float(realized))
    assert metrics["cumulative_loss"] == pytest.approx(float(-realized))
    assert metrics["realized_equity"] == pytest.approx(100000.0 + float(realized))
    assert "sell_exceeds_open_qty" not in metrics["gaps"]

    # 账户普通交易（不挂试验）仍可正常下单入队
    plain = await _place(
        api_client,
        trading_agent,
        side="buy",
        price=10.0,
        qty=100,
        key=f"tb-plain-{uuid.uuid4().hex[:8]}",
    )
    assert plain.status_code == 200, plain.text
    plain_fact = plain.json()["data"]["fact"]
    assert plain_fact["trial_budget_id"] is None


async def test_pause_cancels_pending_trial_buy_orders_and_releases_frozen_cash(
    api_client: AsyncClient, trading_agent: GateFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_session(monkeypatch)
    await _seed_security()
    market = _FreshFakeMarket(Decimal("10.00"))
    monkeypatch.setattr(app.state.trading, "market", market)
    key = await _create_playbook(api_client, trading_agent)
    bid = await _create_budget(
        api_client,
        trading_agent,
        key,
        max_cumulative_loss=100000,
        max_loss_per_trade=5000,
        max_position_pct=0.8,
    )
    before = await _account_state(trading_agent.account_id)
    assert before["frozen_cash"] == Decimal("0.00")

    keys = [f"tb-pend-{i}-{uuid.uuid4().hex[:8]}" for i in range(2)]
    for k in keys:
        resp = await _place(
            api_client, trading_agent, side="buy", price=10.0, qty=100, key=k, trial_budget_id=bid
        )
        assert resp.status_code == 200, resp.text

    # 两笔在途买单占用冻结现金（价格×数量+预估费用）
    frozen = await _account_state(trading_agent.account_id)
    assert frozen["frozen_cash"] > Decimal("2000.00")

    paused = await api_client.post(
        f"/api/v1/strategy/trial-budgets/{bid}/pause",
        headers=_headers(trading_agent),
        json={"reason": "暂停观察"},
    )
    assert paused.status_code == 200, paused.text
    fact = paused.json()["data"]["fact"]
    assert fact["budget"]["status"] == "paused"
    assert len(fact["cancelled_order_ids"]) == 2

    after = await _account_state(trading_agent.account_id)
    assert after["frozen_cash"] == Decimal("0.00")
    assert after["cash"] == before["cash"]

    async with session_scope() as session:
        statuses = (
            await session.execute(
                text(
                    "SELECT idempotency_key, status, reason FROM oms_order WHERE idempotency_key = ANY(:ks)"
                ),
                {"ks": keys},
            )
        ).mappings().all()
    assert {r["status"] for r in statuses} == {"cancelled"}
    assert all("trial_budget_paused" in (r["reason"] or "") for r in statuses)

    # 暂停期间试验买单被拒，普通买单不受影响（不会被误停）
    blocked = await _place(
        api_client,
        trading_agent,
        side="buy",
        price=10.0,
        qty=100,
        key=f"tb-blocked-{uuid.uuid4().hex[:8]}",
        trial_budget_id=bid,
    )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["data"]["code"] == "strategy.trial_budget.paused"
    plain = await _place(
        api_client,
        trading_agent,
        side="buy",
        price=10.0,
        qty=100,
        key=f"tb-other-{uuid.uuid4().hex[:8]}",
    )
    assert plain.status_code == 200, plain.text
