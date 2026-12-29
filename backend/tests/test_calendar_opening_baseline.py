from datetime import date
from decimal import Decimal
from uuid import uuid4

from app.agent.application.calendar import GetCalendar
from app.agent.domain.calendar import EquityPoint


async def test_new_account_does_not_hide_existing_daily_trading_loss():
    old, new = uuid4(), uuid4()

    def point(account, day, equity, flow="0"):
        return EquityPoint(
            account_id=account, trade_date=day, equity_close=Decimal(equity), net_flow=Decimal(flow)
        )

    class Repo:
        async def account_ids_of_agents(self, ids):
            return [old, new]

        async def account_openings(self, ids):
            return {old: date(2026, 11, 1), new: date(2026, 12, 1)}

        async def daily_equity(self, *args, **kwargs):
            return [
                point(old, date(2026, 11, 30), "198034.41"),
                point(old, date(2026, 12, 1), "196791.81"),
                point(new, date(2026, 12, 1), "99000", "99000"),
            ]

    result, gaps = await GetCalendar(None, Repo())._pnl_by_day(
        [], [(date(2026, 12, 1), True, False)]
    )
    assert result[date(2026, 12, 1)]["amount_ex_flow"] == "-1242.60"
    assert result[date(2026, 12, 1)]["pct_ex_flow"] < 0
    assert not gaps


async def test_pre_creation_accounts_are_excluded_but_real_missing_history_stays_a_gap():
    account = uuid4()

    class Repo:
        async def account_ids_of_agents(self, ids):
            return [account]

        async def account_openings(self, ids):
            return {account: date(2026, 12, 1)}

        async def daily_equity(self, *args, **kwargs):
            return []

    result, gaps = await GetCalendar(None, Repo())._pnl_by_day(
        [], [(date(2026, 11, 30), True, False)]
    )
    assert result == {} and not gaps
    result, gaps = await GetCalendar(None, Repo())._pnl_by_day(
        [], [(date(2026, 12, 1), True, False)]
    )
    assert result == {} and "pnl.history_unavailable" in gaps


async def test_imported_snapshots_override_later_account_creation_metadata():
    account = uuid4()

    class Repo:
        async def account_ids_of_agents(self, ids):
            return [account]

        async def account_openings(self, ids):
            return {account: date(2026, 12, 3)}

        async def daily_equity(self, *args, **kwargs):
            return [
                EquityPoint(
                    account_id=account,
                    trade_date=date(2026, 11, 30),
                    equity_close=Decimal(10000),
                    net_flow=Decimal(0),
                ),
                EquityPoint(
                    account_id=account,
                    trade_date=date(2026, 12, 1),
                    equity_close=Decimal(10100),
                    net_flow=Decimal(0),
                ),
            ]

    result, gaps = await GetCalendar(None, Repo())._pnl_by_day(
        [], [(date(2026, 12, 1), True, False)]
    )
    assert result[date(2026, 12, 1)]["amount_ex_flow"] == "100.00"
    assert not gaps
