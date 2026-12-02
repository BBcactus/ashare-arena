"""日权益快照：纯函数（口径）+ 写入用例（幂等/失败隔离）+ 日历返回（有值/留白）。

三段各测一类东西：
- `trading/domain/equity_daily.py`：净出入金方向、两种口径、除零、跨周末/长假的上一交易日；
- `SnapshotDailyEquity`：只交易日写、同日重跑只更新、缺行情记 gap、单账户失败不连坐、
  `CancelledError` 必须继续抛；
- `GetCalendar`：有快照的交易日给两种口径，没有的仍是 null + gap，账户为空另报一个码。
"""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from app.agent.application.calendar import (
    PNL_HISTORY_GAP,
    PNL_NO_ACCOUNT_GAP,
    GetCalendar,
)
from app.agent.domain.calendar import EquityPoint
from app.marketdata.domain.trading_days import previous_trading_day
from app.shared.kernel.errors import DataUnavailable
from app.trading.application.equity_daily import SnapshotDailyEquity
from app.trading.domain.equity_daily import (
    EquityDaily,
    net_flow_of,
    pnl_measures,
)
from app.trading.domain.models import Account, Position, QuoteView
from tests.identity_fixtures import principal_uuid

module_loop = pytest.mark.asyncio(loop_scope="session")

D = Decimal
NOW = datetime(2026, 11, 23, 15, 40, tzinfo=UTC)


# ------------------------------------------------------------ 净出入金与口径


def test_net_flow_counts_only_capital_channels():
    """买卖与手续费是内部转换，不算出入金；资金通道（含运维清零 writeoff）才算。"""
    entries = [
        ("buy", D("-10000.00")),
        ("sell", D("8000.00")),
        ("fee", D("-5.00")),
        ("capital_in", D("5000.00")),
        ("contest_entry", D("-100.00")),
        ("contest_prize", D("300.00")),
        ("contest_refund", D("100.00")),
        ("capital_out", D("-2000.00")),
        # 清零已归档账户：钱不是亏掉的，算流出，日历剔除后盈亏为 0（item 385）
        ("writeoff", D("-500.00")),
    ]
    # 5000 - 100 + 300 + 100 - 2000 - 500
    assert net_flow_of(entries) == D("2800.00")


def test_net_flow_direction_and_zero():
    """正=流入、负=流出，没有出入金就是 0（不是 None，日历要靠它区分「没出入金」）。"""
    assert net_flow_of([]) == D("0.00")
    assert net_flow_of([("capital_in", D("1000.00"))]) == D("1000.00")
    assert net_flow_of([("capital_out", D("-1000.00"))]) == D("-1000.00")


def test_pnl_measures_two_calibers():
    measures = pnl_measures(
        prev_equity=D("100000.00"), equity_close=D("103000.00"), net_flow=D("2000.00")
    )
    assert measures.amount_net == D("3000.00")
    assert measures.pct_net == D("0.030000")
    # 剔除出入金：3000 - 2000 = 1000，才是交易本身赚的
    assert measures.amount_ex_flow == D("1000.00")
    assert measures.pct_ex_flow == D("0.010000")


def test_pnl_measures_negative_and_zero_flow():
    measures = pnl_measures(
        prev_equity=D("100000.00"), equity_close=D("98000.00"), net_flow=D("0.00")
    )
    assert measures.amount_net == D("-2000.00")
    assert measures.amount_ex_flow == D("-2000.00")
    assert measures.pct_net == D("-0.020000")


def test_pnl_measures_splits_flow_from_trading():
    """只充钱不交易：含出入金是 +10000，剔除出入金必须是 0。"""
    measures = pnl_measures(
        prev_equity=D("10000.00"), equity_close=D("20000.00"), net_flow=D("10000.00")
    )
    assert measures.amount_net == D("10000.00")
    assert measures.amount_ex_flow == D("0.00")
    assert measures.amount_ex_flow == D("0.00")


@pytest.mark.parametrize("prev", [D("0.00"), D("-100.00")])
def test_pnl_measures_zero_or_negative_base_has_no_pct(prev):
    """分母 <= 0 时百分比无意义：给 None，不拿 0 当分母，也不编一个 100%。"""
    measures = pnl_measures(prev_equity=prev, equity_close=D("500.00"), net_flow=D("0.00"))
    assert measures.pct_net is None
    assert measures.pct_ex_flow is None
    assert measures.amount_net == D("500.00") - prev


# ---------------------------------------------------------------- 上一交易日


def test_previous_trading_day_crosses_weekend():
    assert previous_trading_day(date(2026, 11, 23)) == date(2026, 11, 20)  # 周一 → 上周五


def test_previous_trading_day_crosses_long_holiday():
    # 2026 国庆：10-01/02/05/06/07/08 休市，10-09（周五）的上一交易日是 09-30
    assert previous_trading_day(date(2026, 10, 9)) == date(2026, 9, 30)


def test_previous_trading_day_crosses_spring_festival():
    # 2026 春节：02-16 至 02-20 休市 + 周末，02-23（周一）的上一交易日是 02-13
    assert previous_trading_day(date(2026, 2, 23)) == date(2026, 2, 13)


# ------------------------------------------------------------- 写入用例（假仓储）


class _FakeRepo:
    def __init__(self, accounts: list[Account], positions=None, flows=None) -> None:
        self.accounts = accounts
        self.positions = positions or {}
        self.flows = flows or {}
        self.rows: dict[tuple[int, date], EquityDaily] = {}
        self.commits = 0
        self.rollbacks = 0
        self.fail_accounts: set[int] = set()
        self.flow_windows: list[tuple[int, date, date]] = []

    async def list_accounts(self):
        return list(self.accounts)

    async def list_positions(self, account_id: int):
        if account_id in self.fail_accounts:
            raise RuntimeError("模拟持仓查询炸了")
        return list(self.positions.get(account_id, ()))

    async def sum_ledger_flow(self, account_id: int, *, after: date, upto: date):
        self.flow_windows.append((account_id, after, upto))
        return self.flows.get(account_id, D("0.00"))

    async def save_equity_daily(self, row: EquityDaily):
        self.rows[(row.account_id, row.trade_date)] = row

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


class _FakeMarket:
    def __init__(self, prices: dict[str, Decimal], failing: bool = False) -> None:
        self.prices = prices
        self.failing = failing

    def _quote(self, code: str) -> QuoteView:
        price = self.prices[code]
        return QuoteView(
            code=code,
            name=code,
            price=price,
            prev_close=price,
            limit_up=price,
            limit_down=price,
            as_of=NOW,
            ingested_at=NOW,
            trade_date=date(2026, 11, 23),
        )

    async def quotes(self, codes):
        if self.failing:
            raise DataUnavailable("行情不可用")
        return {code: self._quote(code) for code in codes if code in self.prices}

    async def quote(self, code):
        if code not in self.prices:
            raise DataUnavailable(f"{code} 没行情")
        return self._quote(code)

    async def book(self, code):
        raise DataUnavailable("不需要五档")


def _account(account_id: int, cash: str = "100000.00") -> Account:
    return Account(
        id=account_id,
        principal_id=1,
        name=f"账户{account_id}",
        currency="CNY",
        initial_capital=D("100000.00"),
        cash=D(cash),
        frozen_cash=D("0.00"),
        withdrawable_cash=D(cash),
        source="personal",
    )


def _position(account_id: int, code: str = "600000", qty: int = 100) -> Position:
    return Position(
        account_id=account_id,
        code=code,
        qty_total=qty,
        qty_available=qty,
        last_price=D("10.000"),
    )


@module_loop
async def test_snapshot_writes_after_close_with_revalued_price():
    """收盘价取行情（10.50），不是持仓里撮合时的 10.00。"""
    repo = _FakeRepo(
        [_account(1, cash="98000.00")],
        positions={1: [_position(1)]},
        flows={1: D("500.00")},
    )
    result = await SnapshotDailyEquity(repo, _FakeMarket({"600000": D("10.500")})).execute(
        trade_date=date(2026, 11, 23)
    )

    assert result["status"] == "done"
    assert result["written"] == 1
    row = repo.rows[(1, date(2026, 11, 23))]
    assert row.equity_close == D("99050.00")  # 98000 + 100 × 10.50
    assert row.cash_close == D("98000.00")
    assert row.net_flow == D("500.00")
    # 净出入金窗口：上一交易日（11-20）之后、当日之前，周末充值才算得进来
    assert repo.flow_windows == [(1, date(2026, 11, 20), date(2026, 11, 23))]


@module_loop
async def test_snapshot_is_idempotent_same_day():
    """同一天跑两次：只有一行，值被更新（唯一约束 + ON CONFLICT 在仓储层）。"""
    repo = _FakeRepo([_account(1)], positions={1: [_position(1)]})
    day = date(2026, 11, 23)
    market = _FakeMarket({"600000": D("10.000")})
    await SnapshotDailyEquity(repo, market).execute(trade_date=day)
    market.prices["600000"] = D("11.000")
    await SnapshotDailyEquity(repo, market).execute(trade_date=day)

    assert len(repo.rows) == 1
    assert repo.rows[(1, day)].equity_close == D("101100.00")


@module_loop
async def test_snapshot_skips_non_trading_day():
    repo = _FakeRepo([_account(1)])
    result = await SnapshotDailyEquity(repo, _FakeMarket({})).execute(
        trade_date=date(2026, 11, 21)  # 周六
    )
    assert result["status"] == "skipped"
    assert result["reason"] == "not_trading_day"
    assert repo.rows == {}


@module_loop
async def test_snapshot_skips_archived_accounts():
    """归档账户不再续写日终快照（item 385）：余额已清零，写进去只会在日历上留一条假亏损。"""
    repo = _FakeRepo(
        [_account(1), _account(2)],
        positions={1: [_position(1)], 2: [_position(2)]},
    )
    repo.accounts[0].archived_at = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    result = await SnapshotDailyEquity(repo, _FakeMarket({"600000": D("10.000")})).execute(
        trade_date=date(2026, 11, 23)
    )

    assert result["written"] == 1
    assert (2, date(2026, 11, 23)) in repo.rows
    assert (1, date(2026, 11, 23)) not in repo.rows


@module_loop
async def test_snapshot_gaps_when_quote_missing_and_never_writes_stale_price():
    """缺行情时不能退回撮合价冒充收盘价：整账户记 gap，这一天留空。"""
    repo = _FakeRepo([_account(1)], positions={1: [_position(1)]})
    result = await SnapshotDailyEquity(repo, _FakeMarket({})).execute(
        trade_date=date(2026, 11, 23)
    )
    assert result["written"] == 0
    assert result["accounts"][0]["status"] == "gap"
    assert "600000" in result["accounts"][0]["gap"]
    assert repo.rows == {}


@module_loop
async def test_snapshot_one_failed_account_does_not_block_others():
    repo = _FakeRepo(
        [_account(1), _account(2)],
        positions={1: [], 2: []},
    )
    repo.fail_accounts = {1}
    result = await SnapshotDailyEquity(repo, _FakeMarket({})).execute(
        trade_date=date(2026, 11, 23)
    )

    status = {row["account_id"]: row["status"] for row in result["accounts"]}
    assert status == {1: "error", 2: "written"}
    assert set(repo.rows) == {(2, date(2026, 11, 23))}
    assert repo.rollbacks == 1  # 失败账户单独回滚


@module_loop
async def test_snapshot_reraises_cancelled_error():
    """11-23 的教训：CancelledError 不能当普通异常吞掉，否则进程停不下来。"""

    class _CancellingRepo(_FakeRepo):
        async def list_positions(self, account_id: int):
            raise asyncio.CancelledError

    repo = _CancellingRepo([_account(1)])
    with pytest.raises(asyncio.CancelledError):
        await SnapshotDailyEquity(repo, _FakeMarket({})).execute(
            trade_date=date(2026, 11, 23)
        )


# ------------------------------------------------------------ 日历读（假权益端口）


class _FakeCalendarRepo:
    async def collect_entries(self, *, agent_ids, start, end):
        return []

    async def collect_stats(self, *, agent_ids, start, end):
        return {}


class _FakeEquity:
    def __init__(self, points: list[EquityPoint], accounts=None) -> None:
        self.points = points
        self.accounts = accounts if accounts is not None else [1]

    async def account_ids_of_agents(self, agent_ids):
        return list(self.accounts)

    async def daily_equity(self, account_ids, *, start, end):
        return [p for p in self.points if start <= p.trade_date <= end]


def _point(day: date, equity: str, flow: str = "0.00", account_id: int = 1) -> EquityPoint:
    return EquityPoint(
        account_id=account_id,
        trade_date=day,
        equity_close=D(equity),
        net_flow=D(flow),
    )


@module_loop
async def test_calendar_pnl_present_for_snapshot_days_across_weekend():
    """周五有快照、周一有快照 → 周一跟周五比（不是跟周日，周日没有快照）。"""
    equity = _FakeEquity(
        [
            _point(date(2026, 11, 20), "100000.00"),
            _point(date(2026, 11, 23), "101500.00", flow="1000.00"),
        ]
    )
    result = await GetCalendar(_FakeCalendarRepo(), equity).execute(
        [1], start=date(2026, 11, 20), end=date(2026, 11, 23)
    )
    days = {day["date"]: day for day in result.fact["days"]}

    # 首日：上一交易日 11-19 没有快照 → 留白
    assert days["2026-11-20"]["pnl"] is None
    # 周六不是交易日，没有收盘价，也没有 pnl
    assert days["2026-11-21"]["pnl"] is None
    assert days["2026-11-22"]["pnl"] is None

    monday = days["2026-11-23"]["pnl"]
    assert monday["source"] == "account_equity_daily"
    assert monday["amount_net"] == "1500.00"
    assert monday["pct_net"] == pytest.approx(0.015)
    assert monday["amount_ex_flow"] == "500.00"
    assert monday["pct_ex_flow"] == pytest.approx(0.005)
    assert PNL_HISTORY_GAP in result.fact["gaps"]  # 11-20 那天确实缺历史


@module_loop
async def test_calendar_pnl_sums_all_bound_accounts():
    equity = _FakeEquity(
        [
            _point(date(2026, 11, 20), "100000.00", account_id=1),
            _point(date(2026, 11, 20), "50000.00", account_id=2),
            _point(date(2026, 11, 23), "103000.00", account_id=1),
            _point(date(2026, 11, 23), "50000.00", account_id=2),
        ],
        accounts=[1, 2],
    )
    result = await GetCalendar(_FakeCalendarRepo(), equity).execute(
        [1], start=date(2026, 11, 23), end=date(2026, 11, 23)
    )
    pnl = result.fact["days"][0]["pnl"]
    assert pnl["amount_net"] == "3000.00"
    # 分母是两账户上一交易日权益之和 150000
    assert pnl["pct_net"] == pytest.approx(0.02)
    assert PNL_HISTORY_GAP not in result.fact["gaps"]


@module_loop
async def test_calendar_pnl_null_and_gap_when_snapshot_missing():
    result = await GetCalendar(_FakeCalendarRepo(), _FakeEquity([])).execute(
        [1], start=date(2026, 11, 10), end=date(2026, 11, 12)
    )
    assert all(day["pnl"] is None for day in result.fact["days"])
    assert PNL_HISTORY_GAP in result.fact["gaps"]
    assert "pnl" in result.gap


@module_loop
async def test_calendar_reports_unbound_account_separately():
    """没有账户是「还没开始」，不是「历史丢了」：给专门的缺口码。"""
    result = await GetCalendar(_FakeCalendarRepo(), _FakeEquity([], accounts=[])).execute(
        [1], start=date(2026, 11, 10), end=date(2026, 11, 12)
    )
    assert PNL_NO_ACCOUNT_GAP in result.fact["gaps"]
    assert PNL_HISTORY_GAP not in result.fact["gaps"]
    assert all(day["pnl"] is None for day in result.fact["days"])


@module_loop
async def test_calendar_without_equity_port_degrades_to_null():
    """不注入权益端口（切片 1 的形态）：pnl 恒 null + gap，不抛异常。"""
    result = await GetCalendar(_FakeCalendarRepo()).execute(
        [1], start=date(2026, 11, 23), end=date(2026, 11, 23)
    )
    assert result.fact["days"][0]["pnl"] is None
    assert PNL_HISTORY_GAP in result.fact["gaps"]


@module_loop
async def test_calendar_zero_prev_equity_yields_null_pct():
    """分母为 0（账户清零）：金额照给，百分比给 null，前端显示「—」。"""
    equity = _FakeEquity(
        [
            _point(date(2026, 11, 20), "0.00"),
            _point(date(2026, 11, 23), "80000.00", flow="80000.00"),
        ]
    )
    result = await GetCalendar(_FakeCalendarRepo(), equity).execute(
        [1], start=date(2026, 11, 23), end=date(2026, 11, 23)
    )
    pnl = result.fact["days"][0]["pnl"]
    assert pnl["amount_net"] == "80000.00"
    assert pnl["pct_net"] is None
    assert pnl["amount_ex_flow"] == "0.00"
    assert pnl["pct_ex_flow"] is None


# ---------------------------------------------------- 幂等：真库唯一约束（无库自动 skip）


@module_loop
async def test_save_equity_daily_upserts_on_conflict():
    """同一天写两次只能有一行，且值被覆盖——靠唯一约束 + ON CONFLICT，不是靠先查后写。

    打真库是因为 `on_conflict_do_update(constraint=...)` 的约束名一旦和迁移里的名字
    对不上，PG 会直接报 UndefinedObject；这种错纯单测和假仓储都发现不了。
    """
    from sqlalchemy import text

    from app.shared.infra.db import session_scope
    from app.trading.domain.equity_daily import EquityDaily as Row
    from app.trading.infrastructure.sql_repository import SqlTradingRepository

    try:
        async with session_scope() as session:
            await session.execute(text("select 1 from account_equity_daily limit 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"幂等约束需要真库：{exc}")

    day = date(2026, 11, 23)
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        account_id = await session.scalar(
            text("insert into capital_account (principal_id, name, cash) "
                 "values (:pid, 'equity-daily-idempotency', 100.00) returning id"),
            {"pid": principal_uuid(9831)},
        )
        try:
            await repo.save_equity_daily(
                Row(
                    account_id=account_id,
                    trade_date=day,
                    equity_close=D("100.00"),
                    cash_close=D("100.00"),
                    net_flow=D("0.00"),
                )
            )
            await repo.commit()
            await repo.save_equity_daily(
                Row(
                    account_id=account_id,
                    trade_date=day,
                    equity_close=D("123.45"),
                    cash_close=D("120.00"),
                    net_flow=D("20.00"),
                )
            )
            await repo.commit()

            rows = (
                await session.execute(
                    text(
                        "select equity_close, cash_close, net_flow from account_equity_daily "
                        "where account_id = :aid and trade_date = :d"
                    ),
                    {"aid": account_id, "d": day},
                )
            ).all()
            assert len(rows) == 1
            assert str(rows[0].equity_close) == "123.45"
            assert str(rows[0].net_flow) == "20.00"
        finally:
            # 收尾：删账户会级联删快照（FK ondelete=CASCADE），不给共享库留垃圾
            await session.execute(
                text("delete from capital_account where id = :aid"), {"aid": account_id}
            )
            await repo.commit()
