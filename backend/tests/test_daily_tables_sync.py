"""四张「此前没有日更生产者」的表：落库用例单测（假端口 + 假仓储，不连库）。

对应 item 115。每张表都钉三件事：
1. 上游 mock 一条 → 写库一次 → 再跑一次不重复（幂等）；
2. 上游拿不到 / 日期不对时按 gap 返回，**不写 0、不落假行**；
3. `asyncio.CancelledError` 继续抛（11-23 复盘教训：吞掉取消会让 task_run 停在 running）。
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime
from decimal import Decimal

import pytest

from app.marketdata.application.sync_daily_tables import (
    SyncMarginTrade,
    SyncMarketIntraday,
    SyncPoolFlow,
)
from app.marketdata.domain.models import MarginTradeRow, PoolFlowRow
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.result import missing, ok
from app.shared.kernel.time import CN_TZ

DAY = date(2026, 11, 20)
MOMENT = datetime(2026, 11, 20, 10, 30, tzinfo=CN_TZ)


# --------------------------------------------------------------------- 假端口
class _Pool:
    def __init__(self, fact: dict | None, *, fail: Exception | None = None) -> None:
        self._fact = fact
        self._fail = fail
        self.calls = 0

    async def execute(self, trade_date: date | None = None):
        self.calls += 1
        if self._fail is not None:
            raise self._fail
        if self._fact is None:
            return missing("上游空", as_of=MOMENT)
        return ok(dict(self._fact), evidence="fake", as_of=MOMENT)


class _MarginPort:
    def __init__(self, rows: list[MarginTradeRow] | None, *, fail: Exception | None = None):
        self._rows = rows
        self._fail = fail
        self.calls = 0

    async def get_margin_trades(self, days: int = 5):
        self.calls += 1
        if self._fail is not None:
            raise self._fail
        return list(self._rows or [])


class _CalendarAdapter:
    def __init__(self, days: tuple[date, ...]) -> None:
        self._days = days

    async def get_calendar(self):
        from app.shared.infra.calendar import TradingCalendar

        return TradingCalendar(self._days)


class _Repo:
    """按主键去重的假仓储：再跑一次只会更新同一行，行数不变。"""

    def __init__(self, *, pools=None, members=None, board_flow=None, stock_flow=None):
        self.rows: dict[tuple, object] = {}
        self.pool_flow: dict[tuple[str, str], PoolFlowRow] = {}
        self.replace_calls = 0
        self.commits = 0
        self._pools = pools or {}
        self._members = members or {}
        self._board_flow = board_flow or {}
        self._stock_flow = stock_flow or {}

    # market_intraday / margin_trade_daily
    async def upsert_market_intraday(self, row, *, ingested_at):
        key = ("market_intraday", row.trade_date, row.captured_at)
        self.rows[key] = row
        return 1

    async def upsert_margin_trade(self, row, *, ingested_at):
        key = ("margin_trade_daily", row.trade_date)
        self.rows[key] = row
        return 1

    # pool_flow 读侧
    async def pool_codes(self, trade_date):
        return {kind: list(codes) for kind, codes in self._pools.items()}

    async def sector_members_by_board(self):
        return {board: list(codes) for board, codes in self._members.items()}

    async def sector_flow_on(self, trade_date):
        return dict(self._board_flow)

    async def stock_flow_on(self, trade_date):
        return dict(self._stock_flow)

    async def replace_pool_flow(self, trade_date, rows, *, ingested_at, source=None):
        self.replace_calls += 1
        self.pool_flow = {(row.kind, row.board_code): row for row in rows}
        return len(self.pool_flow)

    async def commit(self):
        self.commits += 1


def _zt_fact(*, trade_date: date = DAY, count: int = 2, boards=(3, 1), is_final=False):
    return {
        "trade_date": trade_date.isoformat(),
        "is_final": is_final,
        "count": count,
        "stocks": [{"board_count": b} for b in boards],
    }


# ------------------------------------------------------------ market_intraday
async def test_intraday_second_run_updates_same_row() -> None:
    repo = _Repo()
    use_case = SyncMarketIntraday(
        _Pool(_zt_fact()),
        _Pool(_zt_fact(count=1, boards=(1,))),
        _Pool(_zt_fact(count=0, boards=())),
        repo,  # type: ignore[arg-type]
    )
    first = await use_case.execute(trade_date=DAY, captured_at=MOMENT)
    second = await use_case.execute(trade_date=DAY, captured_at=MOMENT)

    assert first.fact["written"] == 1
    assert second.fact["written"] == 1
    assert len(repo.rows) == 1, "同一分钟重复跑必须只留一行"
    row = next(iter(repo.rows.values()))
    assert (row.zt_count, row.zb_count, row.dt_count) == (2, 1, 0)
    assert row.max_board == 3
    # 炸板率 = 炸板 /（涨停 + 炸板）= 1/3，ratio 不是百分数
    assert row.zb_rate == Decimal("0.3333")


async def test_intraday_rejects_yesterday_pool_snapshot() -> None:
    """非交易日 / 上游还没换日：返回的 trade_date 不是目标日 → 记 gap，不落库。"""
    repo = _Repo()
    stale = _zt_fact(trade_date=date(2026, 11, 19))
    use_case = SyncMarketIntraday(
        _Pool(stale), _Pool(stale), _Pool(stale), repo  # type: ignore[arg-type]
    )
    result = await use_case.execute(trade_date=DAY, captured_at=MOMENT)

    assert result.fact is None
    assert "不是 2026-11-20" in (result.gap or "")
    assert repo.rows == {}
    assert repo.commits == 0


async def test_intraday_partial_failure_keeps_other_counts() -> None:
    repo = _Repo()
    use_case = SyncMarketIntraday(
        _Pool(_zt_fact()),
        _Pool(None, fail=DataUnavailable("炸板池超时")),
        _Pool(_zt_fact(count=3, boards=(1,))),
        repo,  # type: ignore[arg-type]
    )
    result = await use_case.execute(trade_date=DAY, captured_at=MOMENT)

    assert result.fact["zt_count"] == 2
    assert result.fact["zb_count"] is None, "拿不到就是 None，不是 0"
    assert result.fact["dt_count"] == 3
    assert result.fact["zb_rate"] is None, "缺一边就算不出炸板率"
    assert any("炸板池超时" in gap for gap in result.fact["gaps"])


async def test_intraday_cancellation_propagates() -> None:
    repo = _Repo()
    use_case = SyncMarketIntraday(
        _Pool(None, fail=asyncio.CancelledError()),
        _Pool(_zt_fact()),
        _Pool(_zt_fact()),
        repo,  # type: ignore[arg-type]
    )
    with pytest.raises(asyncio.CancelledError):
        await use_case.execute(trade_date=DAY, captured_at=MOMENT)
    assert repo.rows == {}


# ---------------------------------------------------------- margin_trade_daily
def _margin(day: date, *, finance: str = "2150862026620") -> MarginTradeRow:
    return MarginTradeRow(
        trade_date=day,
        margin_balance=Decimal(finance) + Decimal(28934345992),
        margin_finance=Decimal(finance),
        margin_securities=Decimal(28934345992),
    )


async def test_margin_writes_only_latest_row_and_is_idempotent() -> None:
    repo = _Repo()
    port = _MarginPort([_margin(DAY), _margin(date(2026, 11, 19))])
    use_case = SyncMarginTrade(port, repo)  # type: ignore[arg-type]

    first = await use_case.execute(trade_date=DAY)
    second = await use_case.execute(trade_date=DAY)

    assert port.calls == 2, "每次都用上游最新值刷新"
    assert len(repo.rows) == 1, "只写最新一行，同一天重复跑不新增"
    assert first.fact["trade_date"] == DAY.isoformat()
    assert second.fact["written"] == 1
    # 北向三列已从表里删掉：不再出现在 payload 里，也不再作为 gap 上报
    assert "margin_stock_count" not in first.fact
    assert "north_deal_amount" not in first.fact
    assert "north_quota_balance" not in first.fact
    assert "structural_gaps" in first.fact


async def test_margin_reports_t_plus_one_lag_against_calendar() -> None:
    """两融 T+1：最新一行落后最近交易日 1 个交易日是正常的，lag 如实写进 task_run 结果。"""
    calendar = _CalendarAdapter((date(2026, 11, 18), date(2026, 11, 19), date(2026, 11, 20)))
    repo = _Repo()
    use_case = SyncMarginTrade(
        _MarginPort([_margin(date(2026, 11, 19))]),
        repo,  # type: ignore[arg-type]
        calendar,  # type: ignore[arg-type]
    )
    result = await use_case.execute(trade_date=DAY)

    assert result.fact["expected_trade_date"] == DAY.isoformat()
    assert result.fact["lag_trading_days"] == 1


async def test_margin_unavailable_is_gap_not_zero() -> None:
    repo = _Repo()
    use_case = SyncMarginTrade(
        _MarginPort(None, fail=DataUnavailable("datacenter 502")), repo  # type: ignore[arg-type]
    )
    result = await use_case.execute(trade_date=DAY)

    assert result.fact is None
    assert "datacenter 502" in (result.gap or "")
    assert repo.rows == {}
    assert repo.commits == 0


async def test_margin_cancellation_propagates() -> None:
    repo = _Repo()
    use_case = SyncMarginTrade(
        _MarginPort(None, fail=asyncio.CancelledError()), repo  # type: ignore[arg-type]
    )
    with pytest.raises(asyncio.CancelledError):
        await use_case.execute(trade_date=DAY)


# ------------------------------------------------------------------- pool_flow
async def test_pool_flow_derives_board_rows_idempotently() -> None:
    repo = _Repo(
        pools={"zt": ["600519", "000001"], "zb": ["000002"], "dt": []},
        members={
            "BK0477": ["600519", "000001", "300750"],
            "BK0478": ["000002"],
            "BK0479": ["600000"],  # 池子里没有，不该出空行
        },
        board_flow={"BK0477": Decimal(1000000), "BK0478": Decimal(250000)},
        stock_flow={
            "600519": Decimal(600000),
            "000001": Decimal(200000),
            "000002": Decimal(50000),
        },
    )
    use_case = SyncPoolFlow(repo)  # type: ignore[arg-type]

    first = await use_case.execute(trade_date=DAY)
    second = await use_case.execute(trade_date=DAY)

    assert first.fact["rows"] == 2  # zt×BK0477 + zb×BK0478
    assert second.fact["rows"] == 2
    assert repo.replace_calls == 2
    assert len(repo.pool_flow) == 2, "按 (kind, board_code) 幂等，不重复插入"
    zt_row = repo.pool_flow[("zt", "BK0477")]
    assert zt_row.main_net == Decimal(1000000)
    assert zt_row.zt_main_net == Decimal(800000)
    assert zt_row.share_pct == Decimal("0.8"), "ratio 不是百分数"
    zb_row = repo.pool_flow[("zb", "BK0478")]
    assert (zb_row.zt_main_net, zb_row.share_pct) == (Decimal(50000), Decimal("0.2"))
    assert first.fact["by_kind"] == {"zt": 1, "zb": 1}


async def test_pool_flow_without_pools_is_gap() -> None:
    repo = _Repo(pools={"zt": [], "zb": [], "dt": []})
    result = await SyncPoolFlow(repo).execute(trade_date=DAY)  # type: ignore[arg-type]

    assert result.fact is None
    assert "pools" in (result.gap or "")
    assert repo.pool_flow == {}
    assert repo.replace_calls == 0


async def test_pool_flow_skips_share_when_board_flow_missing() -> None:
    """板块资金流没采到 → main_net/share_pct 留空，不把「没有」写成 0。"""
    repo = _Repo(
        pools={"zt": ["600519"], "zb": [], "dt": []},
        members={"BK0477": ["600519"]},
        board_flow={},
        stock_flow={"600519": Decimal(600000)},
    )
    result = await SyncPoolFlow(repo).execute(trade_date=DAY)  # type: ignore[arg-type]

    row = repo.pool_flow[("zt", "BK0477")]
    assert row.main_net is None
    assert row.share_pct is None
    assert row.zt_main_net == Decimal(600000)
    assert result.fact["rows"] == 1


# --------------------------------------------------------- 调度与端点注册覆盖
def test_new_daily_jobs_are_registered_in_scheduler_and_registry() -> None:
    """四张表的采集必须挂在现有调度器与端点注册表上（不自建第二套调度）。"""
    from datetime import datetime as dt

    from app.system.application.scheduler import DataScheduler
    from app.system.domain.datasource import endpoint_for_job

    class _Cal:
        async def get_calendar(self):
            from app.shared.infra.calendar import TradingCalendar

            return TradingCalendar((DAY,))

    class _Market:
        calendar = _Cal()

    class _Settings:
        scheduler_force_session = False
        scheduler_interval_seconds = 20.0

    scheduler = DataScheduler(_Settings(), _Market())  # type: ignore[arg-type]
    jobs = {job.name: job for job in scheduler._jobs}
    for name in ("pool-flow", "overseas", "margin"):
        assert name in jobs, f"调度器缺少 {name}"
        assert endpoint_for_job(name) is not None, f"端点注册表缺少 {name}"
        assert jobs[name].at > dt(2026, 11, 20, 15, 0).time()
