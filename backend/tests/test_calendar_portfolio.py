from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.agent.application.calendar_portfolio import (
    GetCalendarPortfolio,
    day_trade_summary,
    replay_holdings,
)
from app.shared.kernel.errors import InvalidArgument


def trade(side, qty, amount, fee="0"):
    return SimpleNamespace(
        account_id="a", code="600000", side=side, qty=qty, amount=Decimal(amount), fee=Decimal(fee)
    )


def test_holdings_replay_includes_fees_and_keeps_cost_on_partial_sell():
    holdings, gaps = replay_holdings(
        [
            trade("buy", 100, "1000", "5"),
            trade("buy", 100, "1200", "5"),
            trade("sell", 100, "1400", "5"),
        ]
    )
    assert holdings[("a", "600000")] == (100, Decimal("11.0500"))
    assert not gaps


def test_fully_sold_position_is_empty_and_reentry_has_new_cost():
    holdings, _ = replay_holdings(
        [trade("buy", 100, "1000"), trade("sell", 100, "1100"), trade("buy", 100, "2000", "5")]
    )
    assert holdings[("a", "600000")] == (100, Decimal("20.0500"))


def test_missing_initial_inventory_is_reported():
    _, gaps = replay_holdings([trade("sell", 100, "1000")])
    assert gaps and "不足" in gaps[0]


async def test_future_day_rejected_before_accessing_repository():
    class Repo:
        async def portfolio_for_day(self, *args):
            raise AssertionError("must not read")

    with pytest.raises(InvalidArgument):
        await GetCalendarPortfolio(Repo()).execute([uuid4()], day=date(2099, 1, 1))


async def test_selected_day_and_agent_scope_forwarded_exactly():
    agent_ids = [uuid4()]

    class Repo:
        async def portfolio_for_day(self, ids, day):
            assert ids == agent_ids and day == date(2026, 11, 23)
            return {"accounts": []}

    assert await GetCalendarPortfolio(Repo()).execute(agent_ids, day=date(2026, 11, 23)) == {
        "accounts": []
    }


@pytest.mark.parametrize("has_price", [True, False])
async def test_repository_replays_selected_day_and_excludes_future_sales(has_price):
    from datetime import datetime

    from app.agent.infrastructure.calendar_repository import SqlCalendarRepository
    from app.shared.kernel.time import CN_TZ

    account_id = uuid4()
    agent_id = uuid4()
    account = SimpleNamespace(id=account_id, name="历史账户", source="personal")
    buy = SimpleNamespace(
        account_id=account_id,
        code="600000",
        side="buy",
        qty=100,
        amount=Decimal(1000),
        fee=Decimal(5),
        traded_at=datetime(2026, 11, 30, 10, tzinfo=CN_TZ),
    )
    sell = SimpleNamespace(
        account_id=account_id,
        code="600000",
        side="sell",
        qty=100,
        amount=Decimal(1200),
        fee=Decimal(5),
        traded_at=datetime(2026, 12, 1, 10, tzinfo=CN_TZ),
    )
    before = SimpleNamespace(
        account_id=account_id,
        trade_date=date(2026, 11, 27),
        equity_close=Decimal(10000),
        cash_close=Decimal(10000),
        net_flow=Decimal(0),
    )
    current = SimpleNamespace(
        account_id=account_id,
        trade_date=date(2026, 11, 30),
        equity_close=Decimal(10095),
        cash_close=Decimal(8995),
        net_flow=Decimal(0),
    )
    responses = [
        [account],
        [buy, sell],
        [],
        [("600000", Decimal(11))] if has_price else [],
        [("600000", "浦发银行")],
        [before, current],
    ]

    class Result:
        def __init__(self, rows):
            self.rows = rows

        def scalars(self):
            return self

        def all(self):
            return self.rows

    class Session:
        async def execute(self, statement):
            return Result(responses.pop(0))

    repo = SqlCalendarRepository(Session())

    async def accounts(ids):
        assert ids == [agent_id]
        return [account_id]

    repo.account_ids_of_agents = accounts
    data = await repo.portfolio_for_day([agent_id], date(2026, 11, 30))
    row = data["accounts"][0]
    assert row["pnl"]["amount_ex_flow"] == "95.00"
    assert len(row["positions"]) == 1
    position = row["positions"][0]
    assert position["qty"] == 100
    assert position["cost_price"] == "10.0500"
    if has_price:
        assert position["market_value"] == "1100.00"
        assert position["unrealized_pnl"] == "95.00"
        assert row["gaps"] == []
    else:
        assert position["market_value"] is None
        assert position["unrealized_pnl"] is None
        assert "收盘价" in row["gaps"][0]
    assert not responses


def test_selected_day_keeps_fully_sold_stock_and_deducts_fees():
    from datetime import datetime

    from app.shared.kernel.time import CN_TZ

    buy = trade("buy", 200, "2000", "5")
    buy.traded_at = datetime(2026, 11, 30, 10, tzinfo=CN_TZ)
    first = trade("sell", 100, "900", "5")
    first.traded_at = datetime(2026, 12, 1, 10, tzinfo=CN_TZ)
    second = trade("sell", 100, "950", "5")
    second.traded_at = datetime(2026, 12, 1, 11, tzinfo=CN_TZ)
    future = trade("buy", 100, "1500", "5")
    future.traded_at = datetime(2026, 12, 2, 10, tzinfo=CN_TZ)
    rows = day_trade_summary([buy, first, second, future], date(2026, 12, 1))["a"]
    assert len(rows) == 1
    assert rows[0]["qty"] == 200 and rows[0]["side"] == "sell"
    assert rows[0]["price"] == "9.25"
    assert rows[0]["amount"] == "1850" and rows[0]["fee"] == "10"
    assert rows[0]["cost_amount"] == "2005.00"
    assert rows[0]["realized_pnl"] == "-165.00"


def test_sell_with_missing_purchase_history_preserves_trade_without_inventing_profit():
    from datetime import datetime

    from app.shared.kernel.time import CN_TZ

    sale = trade("sell", 100, "900", "5")
    sale.traded_at = datetime(2026, 12, 1, 10, tzinfo=CN_TZ)
    row = day_trade_summary([sale], date(2026, 12, 1))["a"][0]
    assert row["qty"] == 100 and row["realized_pnl"] is None
