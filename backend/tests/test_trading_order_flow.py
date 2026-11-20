"""下单/撤单/T+1 的应用层单测：冻结不变量 + 拒单码 + 幂等。"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from app.core.config import Settings
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side, calc_fee
from app.trading.application.matching import roll_t1
from app.trading.application.orders import (
    PlaceOrderCommand,
    cancel_order,
    place_order,
)
from app.trading.domain.models import (
    Account,
    BookLevel,
    BookView,
    Order,
    OrderStatus,
    Position,
    QuoteView,
    Security,
    T1Roll,
)

NOW = datetime(2026, 11, 19, 10, 0, 0, tzinfo=CN_TZ)
TODAY = date(2026, 11, 19)


class FakeRepo:
    def __init__(self) -> None:
        self.accounts: dict[int, Account] = {}
        self.positions: dict[tuple[int, str], Position] = {}
        self.orders: dict[int, Order] = {}
        self.trades: list = []
        self.events: list = []
        self.ledger: list = []
        self.audits: list = []
        self.rolls: dict[tuple[int, date], T1Roll] = {}
        self.securities = {"600000": Security("600000", "浦发银行", "SH", "main", False, "listed")}
        self._next_order_id = 1
        self.commits = 0

    def add_account(self, acc: Account) -> Account:
        acc.id = acc.id or (max(self.accounts) + 1 if self.accounts else 1)
        self.accounts[acc.id] = acc
        return acc

    async def get_account(self, account_id: int, *, for_update: bool = False):
        return self.accounts.get(account_id)

    async def get_account_by_principal(self, principal_id: int, *, for_update: bool = False):
        return next((a for a in self.accounts.values() if a.principal_id == principal_id), None)

    async def list_accounts(self):
        return list(self.accounts.values())

    async def save_account(self, account: Account) -> None:
        self.accounts[account.id] = account

    async def security(self, code: str):
        return self.securities.get(code)

    async def get_position(self, account_id: int, code: str, *, for_update: bool = False):
        return self.positions.get((account_id, code))

    async def list_positions(self, account_id: int):
        return [p for (aid, _), p in self.positions.items() if aid == account_id and p.qty_total > 0]

    async def save_position(self, position: Position) -> None:
        self.positions[(position.account_id, position.code)] = position

    async def add_order(self, order: Order) -> Order:
        order.id = self._next_order_id
        self._next_order_id += 1
        self.orders[order.id] = order
        return order

    async def get_order(self, order_id: int):
        return self.orders.get(order_id)

    async def get_order_for_update(self, order_id: int):
        return self.orders.get(order_id)

    async def find_order_by_idempotency(self, key: str):
        return next((o for o in self.orders.values() if o.idempotency_key == key), None)

    async def save_order(self, order: Order) -> None:
        self.orders[order.id] = order

    async def list_orders(self, account_id: int, *, statuses=None, limit: int = 100):
        rows = [o for o in self.orders.values() if o.account_id == account_id]
        if statuses:
            rows = [o for o in rows if o.status in statuses]
        return rows[:limit]

    async def list_open_orders(self, limit: int = 50):
        return [o for o in self.orders.values() if o.status.is_open][:limit]

    async def add_trade(self, trade):
        self.trades.append(trade)
        return trade

    async def list_trades(self, account_id: int, limit: int = 100):
        return [t for t in self.trades if t.account_id == account_id][:limit]

    async def add_ledger(self, entry):
        self.ledger.append(entry)

    async def list_ledger(self, account_id: int, limit: int = 100):
        return self.ledger[:limit]

    async def try_lock_account(self, account_id: int) -> bool:
        return True

    async def get_roll(self, account_id: int, trade_date: date):
        return self.rolls.get((account_id, trade_date))

    async def add_roll(self, roll: T1Roll) -> T1Roll:
        roll.id = len(self.rolls) + 1
        self.rolls[(roll.account_id, roll.trade_date)] = roll
        return roll

    async def count_trades(self, account_id: int, trade_date: date, *, side=None) -> int:
        return sum(
            1
            for t in self.trades
            if t.account_id == account_id
            and (side is None or t.side is side)
            and t.traded_at.date() == trade_date
        )

    async def add_audit(self, record) -> None:
        self.audits.append(record)

    async def emit(self, event) -> bool:
        """事件回灌：测试里只记录，不连事件中枢。"""
        self.events.append(event)
        return True

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        pass


class FakeMarket:
    def __init__(self, quote: QuoteView, book: BookView | None = None) -> None:
        self._quote = quote
        self._book = book or _book()

    async def quote(self, code: str) -> QuoteView:
        return self._quote

    async def quotes(self, codes: list[str]):
        return {c: self._quote for c in codes}

    async def book(self, code: str) -> BookView:
        return self._book


def _quote() -> QuoteView:
    return QuoteView(
        code="600000",
        name="浦发银行",
        price=Decimal("10.00"),
        prev_close=Decimal("10.00"),
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
        as_of=NOW,
        ingested_at=NOW,
        trade_date=TODAY,
    )


def _book() -> BookView:
    return BookView(
        code="600000",
        bids=(BookLevel(Decimal("9.99"), 500),),
        asks=(BookLevel(Decimal("10.00"), 1000), BookLevel(Decimal("10.01"), 1000)),
        ts=NOW,
        ingested_at=NOW,
        trade_date=TODAY,
        source="test",
    )


def _settings() -> Settings:
    return Settings(dev_principal_id=1)


def _setup(cash: str = "100000.00") -> tuple[FakeRepo, FakeMarket]:
    repo = FakeRepo()
    repo.add_account(
        Account(
            id=None,
            principal_id=1,
            initial_capital=Decimal(cash),
            cash=Decimal(cash),
            withdrawable_cash=Decimal(cash),
        )
    )
    return repo, FakeMarket(_quote())


@pytest.mark.asyncio
async def test_place_buy_freezes_limit_amount_plus_fee_and_cancel_releases():
    repo, market = _setup()
    result = await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(code="600000", side="buy", price=Decimal("10.00"), qty=100),
        now=NOW,
    )
    order = repo.orders[1]
    est_fee = calc_fee(Side.BUY, Decimal("1000.00")).total
    assert order.status is OrderStatus.SUBMITTED
    assert order.est_fee == est_fee
    account = repo.accounts[1]
    assert account.frozen_cash == Decimal("1000.00") + est_fee
    assert account.available_cash == Decimal("100000.00") - Decimal("1000.00") - est_fee
    assert repo.audits[-1].result == "success"
    assert result.fact["status"] == "submitted"

    await cancel_order(repo, _settings(), order.id, now=NOW)
    assert repo.orders[1].status is OrderStatus.CANCELLED
    assert repo.accounts[1].frozen_cash == Decimal("0.00")
    assert repo.accounts[1].available_cash == Decimal("100000.00")


@pytest.mark.asyncio
async def test_place_sell_freezes_position_qty():
    repo, market = _setup()
    repo.positions[(1, "600000")] = Position(
        account_id=1, code="600000", qty_total=500, qty_available=500
    )
    await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(code="600000", side="sell", price=Decimal("10.00"), qty=200),
        now=NOW,
    )
    position = repo.positions[(1, "600000")]
    assert position.frozen_qty == 200
    assert position.sellable_qty == 300

    await cancel_order(repo, _settings(), 1, now=NOW)
    assert repo.positions[(1, "600000")].frozen_qty == 0


@pytest.mark.asyncio
async def test_reject_when_cash_insufficient_and_audit_rejected():
    repo, market = _setup(cash="500.00")
    with pytest.raises(Conflict) as exc:
        await place_order(
            repo,
            market,
            _settings(),
            PlaceOrderCommand(code="600000", side="buy", price=Decimal("10.00"), qty=100),
            now=NOW,
        )
    assert exc.value.code == "risk.insufficient_cash"
    assert repo.orders == {}
    assert repo.accounts[1].frozen_cash == Decimal("0.00")
    assert repo.audits[-1].result == "rejected"


@pytest.mark.asyncio
async def test_reject_bad_lot():
    repo, market = _setup()
    with pytest.raises(InvalidArgument) as exc:
        await place_order(
            repo,
            market,
            _settings(),
            PlaceOrderCommand(code="600000", side="buy", price=Decimal("10.00"), qty=150),
            now=NOW,
        )
    assert exc.value.code == "risk.bad_qty"


@pytest.mark.asyncio
async def test_reject_t1_sell_of_today_buy():
    repo, market = _setup()
    repo.positions[(1, "600000")] = Position(
        account_id=1, code="600000", qty_total=300, qty_available=0
    )
    with pytest.raises(Conflict) as exc:
        await place_order(
            repo,
            market,
            _settings(),
            PlaceOrderCommand(code="600000", side="sell", price=Decimal("10.00"), qty=100),
            now=NOW,
        )
    assert exc.value.code == "risk.insufficient_position"


@pytest.mark.asyncio
async def test_idempotent_place_does_not_double_freeze():
    repo, market = _setup()
    cmd = PlaceOrderCommand(
        code="600000",
        side="buy",
        price=Decimal("10.00"),
        qty=100,
        idempotency_key="abc",
    )
    first = await place_order(repo, market, _settings(), cmd, now=NOW)
    frozen = repo.accounts[1].frozen_cash
    second = await place_order(repo, market, _settings(), cmd, now=NOW)
    assert first.fact["id"] == second.fact["id"]
    assert second.extra["duplicate"] is True
    assert repo.accounts[1].frozen_cash == frozen
    assert len(repo.orders) == 1


@pytest.mark.asyncio
async def test_roll_t1_unlocks_once_per_day():
    repo = FakeRepo()
    repo.add_account(Account(id=None, principal_id=1))
    repo.positions[(1, "600000")] = Position(
        account_id=1, code="600000", qty_total=500, qty_available=0
    )
    morning = datetime(2026, 11, 19, 9, 20, tzinfo=CN_TZ)
    results = await roll_t1(repo, calendar=None, now=morning, force_session=True)
    assert results == [{"account_id": 1, "status": "done"}]
    assert repo.positions[(1, "600000")].qty_available == 500
    assert await roll_t1(repo, calendar=None, now=morning, force_session=True) == []


@pytest.mark.asyncio
async def test_roll_t1_skips_when_buy_filled_today():
    repo = FakeRepo()
    repo.add_account(Account(id=None, principal_id=1))
    repo.positions[(1, "600000")] = Position(
        account_id=1, code="600000", qty_total=500, qty_available=0
    )

    class _Trade:
        account_id = 1
        side = Side.BUY
        traded_at = datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)

    repo.trades.append(_Trade())
    morning = datetime(2026, 11, 19, 10, 30, tzinfo=CN_TZ)
    results = await roll_t1(repo, calendar=None, now=morning, force_session=True)
    assert results == [{"account_id": 1, "status": "skipped"}]
    assert repo.positions[(1, "600000")].qty_available == 0
