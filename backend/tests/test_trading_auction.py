"""开盘集合竞价：时段窗口 + 09:25 开盘价一次性撮合（研究 S1+S2）。

覆盖 `docs/design/auction-matching-research.md` §5.13 的 1–9：
order_window 边界表 / 开盘价资格 / 优先级 / 幂等 / 撤单锁 / 账务 T+1 /
held 口径（在 test_held_session_orders.py）/ matcher 竞价不撮合（在
test_trading_matching.py）。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.shared.kernel.errors import Conflict
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side, calc_fee
from app.trading.application.auction import GAP_PRICE_MISSING, SettleOpenAuction
from app.trading.application.orders import PlaceOrderCommand, cancel_order, place_order
from app.trading.domain.models import (
    Account,
    AuctionSettlement,
    AuctionSnapshot,
    Order,
    Position,
)
from app.trading.domain.session import order_window
from tests.test_trading_order_flow import (
    OWNER_PRINCIPAL_ID,
    FakeMarket,
    FakeRepo,
    _quote,
)

TODAY = date(2026, 11, 19)  # 周四，非节假日
SETTLE_AT = datetime(2026, 11, 19, 9, 25, 10, tzinfo=CN_TZ)


def _at(hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(2026, 11, 19, hh, mm, ss, tzinfo=CN_TZ)


def _settings(**overrides) -> Settings:
    return Settings(
        dev_principal_id=OWNER_PRINCIPAL_ID,
        protection_enabled=False,
        **overrides,
    )


class AuctionMarket(FakeMarket):
    """竞价行情：`auction_quote` 容忍 price=0（R1），`quote` 保留连续竞价口径。"""

    async def auction_quote(self, code: str):
        return self._quote


class AuctionRepo(FakeRepo):
    """在连续竞价 FakeRepo 上补竞价仓储能力。"""

    def __init__(self) -> None:
        super().__init__()
        self.auction_prices: dict[tuple[date, str], Decimal] = {}
        self.auction_volumes: dict[tuple[date, str], int] = {}
        self.auction_amounts: dict[tuple[date, str], Decimal] = {}
        self.settlements: dict[tuple[date, str], AuctionSettlement] = {}
        self._next_trade_id = 1

    async def list_auction_pending_orders(self, *, since, before):
        return [
            order
            for order in self.orders.values()
            if order.auction_pending
            and order.status.is_open
            and order.submitted_at is not None
            and since <= order.submitted_at < before
        ]

    async def get_auction_snapshot(self, trade_date: date, code: str):
        key = (trade_date, code)
        price = self.auction_prices.get(key)
        if price is None or price <= 0:
            return None
        return AuctionSnapshot(
            price=price,
            volume=self.auction_volumes.get(key),
            amount=self.auction_amounts.get(key),
        )

    async def get_auction_settlement(self, trade_date: date, code: str):
        return self.settlements.get((trade_date, code))

    async def upsert_auction_settlement(self, settlement: AuctionSettlement) -> None:
        key = (settlement.trade_date, settlement.code)
        existing = self.settlements.get(key)
        settlement.id = existing.id if existing is not None else uuid4()
        self.settlements[key] = settlement

    async def add_trade(self, trade):
        trade.id = self._next_trade_id
        self._next_trade_id += 1
        self.trades.append(trade)
        return trade


def _account(repo: AuctionRepo, cash: str = "100000.00") -> Account:
    return repo.add_account(
        Account(
            id=None,
            principal_id=OWNER_PRINCIPAL_ID,
            initial_capital=Decimal(cash),
            cash=Decimal(cash),
            withdrawable_cash=Decimal(cash),
        )
    )


async def _pending_order(
    repo: AuctionRepo,
    account: Account,
    *,
    side: Side = Side.BUY,
    price: str = "10.60",
    qty: int = 100,
    at: datetime | None = None,
    auction_pending: bool = True,
) -> Order:
    order = Order(
        account_id=account.id,
        code="600000",
        side=side,
        price=Decimal(price),
        qty=qty,
        submitted_at=at or _at(9, 20),
        auction_pending=auction_pending,
    )
    return await repo.add_order(order)


def _settle(repo: AuctionRepo, market: FakeMarket, settings: Settings):
    return SettleOpenAuction(repo, market, settings).execute(now=SETTLE_AT)


# --------------------------------------------------------------- 1. 时段边界表
@pytest.mark.parametrize(
    ("hh", "mm", "ss", "phase", "place", "held", "cancel", "match", "open_lock", "close_lock"),
    [
        (9, 14, 59, "pre_market", False, False, False, False, False, False),
        # item 478 二期：held 与 full 同权挂单，held 列恒等于 place 列；
        # can_cancel 仍守交易所撤单锁（09:20–09:25 / 14:57–15:00）。
        (9, 15, 0, "call_auction_open", True, True, True, False, False, False),
        (9, 15, 30, "call_auction_open", True, True, True, False, False, False),
        (9, 19, 59, "call_auction_open", True, True, True, False, False, False),
        (9, 20, 0, "call_auction_locked", True, True, False, False, True, False),
        (9, 24, 59, "call_auction_locked", True, True, False, False, True, False),
        (9, 25, 0, "auction_settled", True, True, True, False, False, False),
        (9, 29, 59, "auction_settled", True, True, True, False, False, False),
        (9, 30, 0, "morning", True, True, True, True, False, False),
        (11, 30, 0, "lunch_break", True, True, True, False, False, False),
        (14, 56, 59, "afternoon", True, True, True, True, False, False),
        (14, 57, 0, "closing_auction", True, True, False, False, False, True),
        (15, 0, 0, "closed", False, False, False, False, False, False),
    ],
)
def test_order_window_boundaries(
    hh, mm, ss, phase, place, held, cancel, match, open_lock, close_lock
) -> None:
    window = order_window(_at(hh, mm, ss))

    assert window.phase.value == phase
    assert window.can_place is place
    assert window.can_place_held is held
    assert window.can_cancel is cancel
    assert window.can_match is match
    assert window.open_cancel_locked is open_lock
    assert window.close_cancel_locked is close_lock


# ------------------------------------------------------- 2. 竞价窗口下单（R1）
@pytest.mark.asyncio
async def test_place_order_in_auction_tolerates_zero_price_and_stale_date() -> None:
    """09:16 行情可能有 price=0、trade_date 还是昨天：不能因此拒竞价单（R1）。"""
    repo, _ = _setup_flow_repo()
    market = AuctionMarket(
        replace(_quote(), price=Decimal("0.00"), trade_date=date(2026, 11, 18), as_of=_at(9, 16))
    )

    await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(code="600000", side="buy", price=Decimal("10.00"), qty=100),
        now=_at(9, 16),
    )

    order = next(iter(repo.orders.values()))
    assert order.auction_pending is True
    assert order.status.value == "submitted"


@pytest.mark.asyncio
async def test_held_order_placed_in_open_auction_settles_at_open_price() -> None:
    """item 478：09:16 放开 held 后，埋伏单必须照样进 09:25 结算（放开 ≠ 漏撮合）。"""
    repo = AuctionRepo()
    _account(repo)
    repo.auction_prices[(TODAY, "600000")] = Decimal("10.50")
    now = _at(9, 16)
    market = AuctionMarket(
        replace(_quote(), price=Decimal("0.00"), trade_date=date(2026, 11, 18), as_of=now)
    )

    await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(
            code="600000",
            side="buy",
            price=Decimal("10.60"),
            qty=100,
            session_access="held",
            session_id="run-held-1",
        ),
        now=now,
    )
    order = next(iter(repo.orders.values()))
    assert order.auction_pending is True

    summary = await _settle(repo, AuctionMarket(_quote()), _settings())

    assert summary.filled_orders == 1
    assert repo.trades[0].price == Decimal("10.50")
    assert repo.trades[0].match_type == "open_auction"
    assert order.status.value == "filled"
    assert order.auction_pending is False


@pytest.mark.asyncio
async def test_place_order_after_open_is_not_auction_pending() -> None:
    repo, _ = _setup_flow_repo()
    now = _at(9, 31)
    market = AuctionMarket(replace(_quote(), as_of=now))

    await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(code="600000", side="buy", price=Decimal("10.00"), qty=100),
        now=now,
    )

    assert next(iter(repo.orders.values())).auction_pending is False


@pytest.mark.asyncio
async def test_place_order_auction_quote_too_old_is_rejected() -> None:
    repo, _ = _setup_flow_repo()
    market = AuctionMarket(replace(_quote(), as_of=_at(9, 0)))

    with pytest.raises(Conflict) as excinfo:
        await place_order(
            repo,
            market,
            _settings(auction_quote_max_age_seconds=60),
            PlaceOrderCommand(code="600000", side="buy", price=Decimal("10.00"), qty=100),
            now=_at(9, 16),
        )

    assert excinfo.value.code == "quote.stale"


# ------------------------------------------------------------- 3. 开盘价资格
@pytest.mark.asyncio
async def test_buy_at_or_above_open_fills_at_open_price() -> None:
    repo = AuctionRepo()
    account = _account(repo)
    repo.auction_prices[(TODAY, "600000")] = Decimal("10.50")
    order = await _pending_order(repo, account, price="10.60", qty=100)

    summary = await _settle(repo, AuctionMarket(_quote()), _settings())

    assert summary.filled_orders == 1
    assert summary.filled_qty == 100
    assert repo.trades[0].price == Decimal("10.50")
    assert repo.trades[0].match_type == "open_auction"
    assert order.status.value == "filled"
    assert order.auction_pending is False
    fee = calc_fee(Side.BUY, Decimal("1050.00")).total
    assert account.cash == Decimal("100000.00") - Decimal("1050.00") - fee
    # T+1：竞价买入当天不可卖
    position = repo.positions[(account.id, "600000")]
    assert position.qty_total == 100
    assert position.qty_available == 0
    settlement = repo.settlements[(TODAY, "600000")]
    assert settlement.status == "settled"
    assert settlement.source == "auction_daily"
    assert settlement.filled_orders == 1


@pytest.mark.asyncio
async def test_settlement_emits_event_with_open_price_and_auction_volume() -> None:
    """09:25 结算后按账户发 `trading.auction_settled`：agent 不用再查一次竞价。"""
    repo = AuctionRepo()
    account = _account(repo)
    repo.auction_prices[(TODAY, "600000")] = Decimal("10.50")
    repo.auction_volumes[(TODAY, "600000")] = 123_400
    repo.auction_amounts[(TODAY, "600000")] = Decimal("1295700.00")
    await _pending_order(repo, account, price="10.60", qty=100)

    await _settle(repo, AuctionMarket(_quote()), _settings())

    (event,) = [e for e in repo.events if e.type == "trading.auction_settled"]
    assert event.subject_id == "600000"
    assert event.payload["account_id"] == account.id
    assert event.payload["open_price"] == "10.50"
    assert event.payload["auction_volume"] == 123_400
    assert event.payload["auction_amount"] == "1295700.00"
    assert event.payload["status"] == "settled"
    assert event.payload["filled_orders"] == 1
    assert event.payload["filled_qty"] == 100
    assert event.payload["source"] == "auction_daily"
    # R2：dedupe key = (date, code, account, status, settle_revision)。
    # revision 是回执内容摘要——同内容重放稳定、内容变化才换。
    revision = event.payload["settle_revision"]
    assert revision and event.dedupe_key == (
        f"auction_settled:{TODAY}:600000:{account.id}:settled:{revision}"
    )


@pytest.mark.asyncio
async def test_settlement_gap_event_reports_missing_price() -> None:
    repo = AuctionRepo()
    account = _account(repo)
    await _pending_order(repo, account, price="10.60", qty=100)

    await _settle(
        repo, AuctionMarket(replace(_quote(), price=Decimal("0.00"))), _settings()
    )

    (event,) = [e for e in repo.events if e.type == "trading.auction_settled"]
    assert event.payload["status"] == "gap"
    assert event.payload["open_price"] is None
    assert event.payload["filled_orders"] == 0
    assert GAP_PRICE_MISSING in event.payload["gaps"]


@pytest.mark.asyncio
async def test_sell_at_or_below_open_fills_at_open_price() -> None:
    repo = AuctionRepo()
    account = _account(repo)
    repo.positions[(account.id, "600000")] = Position(
        account_id=account.id,
        code="600000",
        qty_total=200,
        qty_available=200,
        frozen_qty=100,
        cost_price=Decimal("9.0000"),
    )
    repo.auction_prices[(TODAY, "600000")] = Decimal("10.50")
    order = await _pending_order(repo, account, side=Side.SELL, price="10.40", qty=100)

    await _settle(repo, AuctionMarket(_quote()), _settings())

    assert repo.trades[0].price == Decimal("10.50")
    assert order.status.value == "filled"
    position = repo.positions[(account.id, "600000")]
    assert position.qty_total == 100
    assert position.frozen_qty == 0


@pytest.mark.asyncio
async def test_order_not_crossing_open_price_stays_open() -> None:
    repo = AuctionRepo()
    account = _account(repo)
    repo.auction_prices[(TODAY, "600000")] = Decimal("10.50")
    order = await _pending_order(repo, account, price="10.40", qty=100)

    summary = await _settle(repo, AuctionMarket(_quote()), _settings())

    assert summary.filled_orders == 0
    assert summary.skipped == 1
    assert repo.trades == []
    assert order.status.value == "submitted"
    # 未成交的竞价单 09:30 由 matcher 清标记转连续竞价（R14）。
    assert order.auction_pending is True


@pytest.mark.asyncio
async def test_orders_submitted_after_0925_are_not_settled() -> None:
    """09:25–09:30 的「券商暂存」单不参与 09:25 结算（D1=B）。"""
    repo = AuctionRepo()
    account = _account(repo)
    repo.auction_prices[(TODAY, "600000")] = Decimal("10.50")
    order = await _pending_order(repo, account, at=_at(9, 27))

    await _settle(repo, AuctionMarket(_quote()), _settings())

    assert repo.trades == []
    assert order.status.value == "submitted"


# --------------------------------------------------------------- 4. 优先级
@pytest.mark.asyncio
async def test_price_priority_then_time_then_id() -> None:
    repo = AuctionRepo()
    account = _account(repo)
    repo.auction_prices[(TODAY, "600000")] = Decimal("10.50")
    low = await _pending_order(repo, account, price="10.55", qty=100)
    high_same_time = await _pending_order(repo, account, price="10.60", qty=100)

    await _settle(repo, AuctionMarket(_quote()), _settings())

    assert [trade.order_id for trade in repo.trades] == [high_same_time.id, low.id]
    assert all(trade.price == Decimal("10.50") for trade in repo.trades)


# ----------------------------------------------------------------- 5. 幂等
@pytest.mark.asyncio
async def test_settlement_is_idempotent() -> None:
    repo = AuctionRepo()
    account = _account(repo)
    repo.auction_prices[(TODAY, "600000")] = Decimal("10.50")
    await _pending_order(repo, account, price="10.60", qty=100)

    await _settle(repo, AuctionMarket(_quote()), _settings())
    await _settle(repo, AuctionMarket(_quote()), _settings())

    assert len(repo.trades) == 1
    assert len([o for o in repo.orders.values() if o.status.value == "filled"]) == 1


# --------------------------------------------------------- 6. 开盘价缺失 gap
@pytest.mark.asyncio
async def test_missing_open_price_writes_gap_and_skips() -> None:
    repo = AuctionRepo()
    account = _account(repo)
    order = await _pending_order(repo, account, price="10.60", qty=100)
    market = AuctionMarket(replace(_quote(), price=Decimal("0.00")))

    summary = await _settle(repo, market, _settings())

    assert repo.trades == []
    assert order.status.value == "submitted"
    assert any(GAP_PRICE_MISSING in gap for gap in summary.gaps)
    settlement = repo.settlements[(TODAY, "600000")]
    assert settlement.status == "gap"
    assert settlement.gap == GAP_PRICE_MISSING


@pytest.mark.asyncio
async def test_live_quote_is_fallback_when_auction_daily_missing() -> None:
    repo = AuctionRepo()
    account = _account(repo)
    await _pending_order(repo, account, price="10.60", qty=100)
    market = AuctionMarket(replace(_quote(), price=Decimal("10.50"), as_of=_at(9, 25)))

    await _settle(repo, market, _settings())

    assert repo.trades[0].price == Decimal("10.50")
    assert repo.settlements[(TODAY, "600000")].source == "quote"


# --------------------------------------------------------------- 7. 撤单锁
@pytest.mark.asyncio
async def test_cancel_locked_between_0920_and_0925() -> None:
    repo, _ = _setup_flow_repo()
    await place_order(
        repo,
        AuctionMarket(replace(_quote(), as_of=_at(9, 16))),
        _settings(),
        PlaceOrderCommand(code="600000", side="buy", price=Decimal("10.00"), qty=100),
        now=_at(9, 16),
    )
    order = next(iter(repo.orders.values()))

    with pytest.raises(Conflict) as excinfo:
        await cancel_order(repo, _settings(), order.id, now=_at(9, 21))

    assert excinfo.value.code == "order.auction_cancel_locked"


@pytest.mark.asyncio
async def test_cancel_locked_between_1457_and_1500() -> None:
    repo, _ = _setup_flow_repo()
    now = _at(14, 0)
    await place_order(
        repo,
        AuctionMarket(replace(_quote(), as_of=now)),
        _settings(),
        PlaceOrderCommand(code="600000", side="buy", price=Decimal("10.00"), qty=100),
        now=now,
    )
    order = next(iter(repo.orders.values()))

    with pytest.raises(Conflict) as excinfo:
        await cancel_order(repo, _settings(), order.id, now=_at(14, 58))

    assert excinfo.value.code == "order.closing_auction_cancel_locked"


# --------------------------------------------------------------- 8. 成交量比例
@pytest.mark.asyncio
async def test_participation_rate_rounds_to_lots() -> None:
    repo = AuctionRepo()
    account = _account(repo)
    repo.auction_prices[(TODAY, "600000")] = Decimal("10.50")
    order = await _pending_order(repo, account, price="10.60", qty=1000)

    await _settle(
        repo, AuctionMarket(_quote()), _settings(auction_participation_rate=0.3)
    )

    assert order.filled_qty == 300
    assert repo.trades[0].qty == 300


# --------------------------------------------------------------- 9. 账户锁忙
@pytest.mark.asyncio
async def test_account_busy_leaves_order_pending_and_reports_gap(monkeypatch) -> None:
    repo = AuctionRepo()
    account = _account(repo)
    repo.auction_prices[(TODAY, "600000")] = Decimal("10.50")
    order = await _pending_order(repo, account, price="10.60", qty=100)

    async def _never(_account_id):
        return False

    monkeypatch.setattr(repo, "try_lock_account", _never)

    summary = await _settle(repo, AuctionMarket(_quote()), _settings())

    assert repo.trades == []
    assert order.auction_pending is True
    assert any("auction.account_busy" in gap for gap in summary.gaps)
    # A1 评审 F1：本轮有未收口缺口时台账不得写 settled——否则重跑被整体短路，
    # 漏结的委托只能等 09:30 转连续竞价（成交价不再是定盘价）。
    settlement = repo.settlements[(TODAY, "600000")]
    assert settlement.status == "partial"
    assert "auction.account_busy" in settlement.gap


@pytest.mark.asyncio
async def test_account_busy_retry_settles_at_open_price_without_refill(
    monkeypatch,
) -> None:
    """F1 重试路径：busy 轮写 partial，解锁后重跑把委托按定盘价结掉、不重复成交。"""
    repo = AuctionRepo()
    account = _account(repo)
    repo.auction_prices[(TODAY, "600000")] = Decimal("10.50")
    order = await _pending_order(repo, account, price="10.60", qty=100)

    async def _never(_account_id):
        return False

    monkeypatch.setattr(repo, "try_lock_account", _never)
    first = await _settle(repo, AuctionMarket(_quote()), _settings())
    assert any("auction.account_busy" in gap for gap in first.gaps)
    assert repo.settlements[(TODAY, "600000")].status == "partial"

    async def _ok(_account_id):
        return True

    monkeypatch.setattr(repo, "try_lock_account", _ok)

    second = await _settle(repo, AuctionMarket(_quote()), _settings())

    assert second.filled_orders == 1
    assert order.auction_pending is False
    assert order.status.value == "filled"
    assert len(repo.trades) == 1, "重试轮不得二次成交"
    assert repo.trades[0].price == Decimal("10.50"), "重试补结仍按定盘价"
    settlement = repo.settlements[(TODAY, "600000")]
    assert settlement.status == "settled"
    assert (settlement.filled_orders, settlement.filled_qty) == (1, 100)


@pytest.mark.asyncio
async def test_zero_fill_settle_keeps_pending_and_marks_partial() -> None:
    """F1 要求④：`settle_fills` 没产生成交（现金并发异常不足）不得清 pending。

    订单留在竞价池、台账 partial 等重跑；若照旧清标记，该单既不成交也不在池，
    台账计数与真实 trade 不一致且重跑无法修复。
    """
    repo = AuctionRepo()
    account = _account(repo, cash="100000.00")
    repo.auction_prices[(TODAY, "600000")] = Decimal("10.50")
    order = await _pending_order(repo, account, price="10.60", qty=100)
    # 模拟「冻结之后、结算之前」账户现金被并发扣减到不足额（列读会看到新值）。
    account.cash = Decimal("500.00")

    summary = await _settle(repo, AuctionMarket(_quote()), _settings())

    assert repo.trades == []
    assert order.auction_pending is True, "零成交不得清竞价池标记"
    assert summary.filled_orders == 0
    assert any("auction.settle_no_fill" in gap for gap in summary.gaps), summary.gaps
    settlement = repo.settlements[(TODAY, "600000")]
    assert settlement.status == "partial"

    account.cash = Decimal("100000.00")
    second = await _settle(repo, AuctionMarket(_quote()), _settings())
    assert second.filled_orders == 1
    assert len(repo.trades) == 1
    assert repo.settlements[(TODAY, "600000")].status == "settled"


def _setup_flow_repo() -> tuple[FakeRepo, FakeMarket]:
    repo = FakeRepo()
    repo.add_account(
        Account(
            id=None,
            principal_id=OWNER_PRINCIPAL_ID,
            initial_capital=Decimal("100000.00"),
            cash=Decimal("100000.00"),
            withdrawable_cash=Decimal("100000.00"),
        )
    )
    return repo, FakeMarket(_quote())


__all__ = ["AuctionMarket", "AuctionRepo"]
