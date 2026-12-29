"""四张「此前没有日更生产者」的表：落库用例单测（假端口 + 假仓储，不连库）。

对应 item 115。每张表都钉三件事：
1. 上游 mock 一条 → 写库一次 → 再跑一次不重复（幂等）；
2. 上游拿不到 / 日期不对时按 gap 返回，**不写 0、不落假行**；
3. `asyncio.CancelledError` 继续抛（11-23 复盘教训：吞掉取消会让 task_run 停在 running）。
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from app.marketdata.application.sync_daily_tables import (
    SyncMarginTrade,
    SyncMarketIntraday,
    SyncPoolFlow,
)
from app.marketdata.domain.models import MarginTradeRow, PoolFlowRow
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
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
        self.days: list[int] = []

    async def get_margin_trades(self, days: int = 5):
        self.calls += 1
        self.days.append(days)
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


async def test_margin_writes_all_fetched_rows_idempotently() -> None:
    """上游返回的窗口内每一行都落库（漏采那天下一轮能自愈），重复跑不新增。"""
    repo = _Repo()
    port = _MarginPort([_margin(DAY), _margin(date(2026, 11, 19))])
    use_case = SyncMarginTrade(port, repo)  # type: ignore[arg-type]

    first = await use_case.execute(trade_date=DAY)
    second = await use_case.execute(trade_date=DAY)

    assert port.calls == 2, "每次都用上游最新值刷新"
    assert len(repo.rows) == 2, "窗口内两行都写，按 trade_date 幂等不新增"
    assert first.fact["trade_date"] == DAY.isoformat()
    assert first.fact["fetched"] == 2
    assert second.fact["written"] == 2
    assert first.fact["written_dates"] == [
        date(2026, 11, 19).isoformat(),
        DAY.isoformat(),
    ]
    assert first.fact["rejected_dates"] == []
    # 北向三列已从表里删掉：不再出现在 payload 里，也不再作为 gap 上报
    assert "margin_stock_count" not in first.fact
    assert "north_deal_amount" not in first.fact
    assert "north_quota_balance" not in first.fact
    assert "structural_gaps" in first.fact


async def test_margin_skips_only_dirty_row_in_window() -> None:
    """窗口内某天金额像亿元：只跳过那天，其余行照写，gap 里点名。"""
    repo = _Repo()
    dirty = MarginTradeRow(
        trade_date=date(2026, 11, 18),
        margin_balance=Decimal("2.0"),
        margin_finance=Decimal("1.2"),
        margin_securities=Decimal("0.8"),
    )
    use_case = SyncMarginTrade(
        _MarginPort([_margin(DAY), _margin(date(2026, 11, 19)), dirty]),
        repo,  # type: ignore[arg-type]
    )

    result = await use_case.execute(trade_date=DAY)

    assert result.fact is not None
    assert result.fact["written"] == 2
    assert result.fact["rejected_dates"] == [date(2026, 11, 18).isoformat()]
    assert "2026-11-18" in (result.gap or "")
    assert ("margin_trade_daily", date(2026, 11, 18)) not in repo.rows


async def test_margin_days_requests_older_window_for_backfill() -> None:
    """`days=8` 必须原样传给上游端口（窗口外历史回补的入口）。"""
    base = date(2026, 11, 20)
    older = [base - timedelta(days=offset) for offset in range(8)]
    repo = _Repo()
    port = _MarginPort([_margin(day) for day in older])
    use_case = SyncMarginTrade(port, repo)  # type: ignore[arg-type]

    result = await use_case.execute(trade_date=DAY, days=8)

    assert port.days == [8]
    assert result.fact["fetched"] == 8
    assert min(result.fact["written_dates"]) == min(day.isoformat() for day in older)


@pytest.mark.parametrize("days", [0, -1, 31])
async def test_margin_rejects_out_of_range_days(days: int) -> None:
    """用例层挡非法窗口：1–30（上游 pageSize 上限），请求上游前就抛 InvalidArgument。"""
    port = _MarginPort([_margin(DAY)])
    use_case = SyncMarginTrade(port, _Repo())  # type: ignore[arg-type]

    with pytest.raises(InvalidArgument):
        await use_case.execute(trade_date=DAY, days=days)

    assert port.calls == 0, "非法窗口不该发出上游请求"


async def test_margin_accepts_upper_bound_days() -> None:
    """30 是合法上界（不是 off-by-one 的边界外）。"""
    port = _MarginPort([_margin(DAY)])
    use_case = SyncMarginTrade(port, _Repo())  # type: ignore[arg-type]

    result = await use_case.execute(trade_date=DAY, days=30)

    assert port.days == [30]
    assert result.fact is not None


def test_sync_marketdata_cli_passes_margin_days(monkeypatch) -> None:
    """`--margin-days 8` 经 CLI 透传到 `run_sync(margin_days=…)`。"""
    import scripts.sync_marketdata as cli

    captured: dict = {}

    class _Container:
        def __init__(self, _settings) -> None:
            pass

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    async def _run_sync(_container, what, **kwargs):
        captured["what"] = what
        captured.update(kwargs)
        return {"margin": {"fact": {"written": 8}, "gap": None}}

    monkeypatch.setattr(cli, "MarketDataContainer", _Container)
    monkeypatch.setattr(cli, "run_sync", _run_sync)

    assert cli.main(["--what", "margin", "--margin-days", "8"]) == 0
    assert captured["what"] == ["margin"]
    assert captured["margin_days"] == 8

    # 越界值在起容器前就拒绝（上游 pageSize 上限 30）
    assert cli.main(["--what", "margin", "--margin-days", "31"]) == 2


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
    # 吃 A 股收盘后数据的日任务：必须排在 15:00 之后
    for name in ("pool-flow", "margin"):
        assert name in jobs, f"调度器缺少 {name}"
        assert endpoint_for_job(name) is not None, f"端点注册表缺少 {name}"
        assert jobs[name].at > dt(2026, 11, 20, 15, 0).time()

    # 外盘跟的是各市场自己的收盘（2026-12-04 拆分）：五个任务都得注册，
    # 且不受 A 股交易日历约束，因此不能用「15:00 之后」来衡量。
    for name in (
        "overseas:eu",
        "overseas:us",
        "overseas:asia",
        "overseas:hk",
        "overseas:catchup",
    ):
        assert name in jobs, f"调度器缺少 {name}"
        assert endpoint_for_job(name) is not None, f"端点注册表缺少 {name}"
        assert jobs[name].trading_day_only is False


async def test_margin_all_failed_keeps_partial_flag() -> None:
    """上游全挂返回 missing 时 fact 必须带 partial，调度器才知道本周没完成。"""
    repo = _Repo()
    use_case = SyncMarginTrade(_MarginPort(None, fail=DataUnavailable("502")), repo)  # type: ignore[arg-type]
    result = await use_case.execute(trade_date=DAY)
    assert result.fact is None
    assert result.extra.get("partial") is True


async def test_members_total_failure_marks_partial() -> None:
    """板块成分全失败：missing 结果带 partial，不能退化成「无 partial 字段的失败」。"""
    from app.marketdata.application.sync import SyncSectorMembers

    class _Port:
        async def get_sector_members(self, code):
            raise DataUnavailable("push2 502")

    class _R:
        async def list_sector_codes(self, kind=None):
            return ["BK1", "BK2"]

    result = await SyncSectorMembers(_Port(), _R()).execute()  # type: ignore[arg-type]
    assert result.fact is None
    assert result.extra.get("partial") is True
    assert result.extra.get("failed") == 2


async def test_members_all_empty_keeps_gap_count_and_retries() -> None:
    """全空成分也不能退化成「无 gap 的成功」：gap_count 保留，调度器本周内重试。"""
    from app.marketdata.application.sync import SyncSectorMembers

    class _Port:
        async def get_sector_members(self, code):
            return []

    class _R:
        async def list_sector_codes(self, kind=None):
            return ["BK1", "BK2"]

    result = await SyncSectorMembers(_Port(), _R()).execute()  # type: ignore[arg-type]

    assert result.fact is None
    assert result.extra.get("partial") is True
    assert result.extra.get("empty") == 2
    # 空结果不能被冲成 0：两处缺口都要留下
    assert result.extra.get("gap_count") == 2
    assert "空成分" in result.gap


async def test_members_some_empty_is_not_partial() -> None:
    """单个板块空成分是上游正常返回（板块确实没有成分），不算未完成。"""
    from app.marketdata.application.sync import SyncSectorMembers
    from app.marketdata.domain.models import SectorMember as _SectorMember

    class _Port:
        async def get_sector_members(self, code):
            if code == "BK2":
                return []
            return [
                _SectorMember(
                    sector_code=code, code="600000", name="浦发银行",
                    price=1, change_pct=0.01, amount=1, turnover_pct=0.01,
                )
            ]

    class _R:
        async def list_sector_codes(self, kind=None):
            return ["BK1", "BK2"]

        async def replace_sector_members(
            self, board_code, board_name, codes, *, ingested_at, source=None
        ):
            return len(codes)

        async def commit(self):
            return None

    result = await SyncSectorMembers(_Port(), _R()).execute()  # type: ignore[arg-type]

    assert result.fact["partial"] is False
    assert result.fact["empty"] == 1
    assert result.fact["gap_count"] == 1  # 缺口仍要报，但不阻塞完成标记
