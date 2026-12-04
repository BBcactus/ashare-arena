"""个股日线采集单测（不连库不联网）。

覆盖：
- 当日批量快照只补「库里没有 / 0 值占位」的票，已有正常行不重写；
- 快照只在「目标日=今天 且 已收盘 且 日历确认交易日」时启用（盘中/历史不走）；
- 快照失败/为空退回逐只，不把任务打挂；
- 断点续跑：同一批跑第二遍不重复拉（快照幂等 + 已到 end 的票不再逐只取）；
- 预算用注入时钟模拟中断，剩余票留给下一轮；
- 停牌/退市（latest < beg）只记 stale gap，不逐只重试；
- 快照解析单位（手→股、百分数→比例）与分页；
- 仓储 `repair_zero` 只在 0 值占位行上 DO UPDATE。
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.dialects import postgresql

from app.marketdata.application.collect_daily_kline import (
    CollectDailyKline,
    _amount_gap,
    _zero_placeholder,
)
from app.marketdata.domain.models import DailyBar, DailySnapshot
from app.marketdata.domain.source_health import note_source
from app.marketdata.infrastructure.daily_snapshot_source import (
    EastmoneyDailySnapshotAdapter,
    parse_daily_snapshot_row,
)
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ

DAY = date(2026, 11, 23)  # 周一
PREV_DAY = date(2026, 11, 20)  # 上一交易日（周五）
AFTER_CLOSE = datetime(2026, 11, 23, 15, 30, tzinfo=CN_TZ)
INTRADAY = datetime(2026, 11, 23, 11, 0, tzinfo=CN_TZ)
BEG = DAY - timedelta(days=9)


def _bar(
    code: str,
    *,
    trade_date: date = DAY,
    close: str = "10.00",
    amount: str | None = "100000",
) -> DailyBar:
    return DailyBar(
        code=code,
        trade_date=trade_date,
        open=Decimal("9.90"),
        high=Decimal("10.20"),
        low=Decimal("9.80"),
        close=Decimal(close),
        volume=10000,
        amount=Decimal(amount) if amount is not None else None,
        change_pct=Decimal("0.0123"),
        as_of=AFTER_CLOSE,
        ingested_at=AFTER_CLOSE,
    )


class FakeSource:
    def __init__(self, bars: dict[str, list[DailyBar]] | None = None) -> None:
        self.bars = bars or {}
        self.calls: list[str] = []

    async def get_daily_kline(self, code: str, beg: date, end: date):
        self.calls.append(code)
        if code in self.bars:
            return self.bars[code]
        return [_bar(code, trade_date=end)]


class FakeSnapshot:
    def __init__(
        self,
        bars: list[DailyBar] | None = None,
        *,
        fail: bool = False,
        failed_pages: tuple[int, ...] = (),
        truncated: bool = False,
    ) -> None:
        self.bars = bars or []
        self.fail = fail
        self.failed_pages = failed_pages
        self.truncated = truncated
        self.calls = 0

    async def get_daily_snapshot(self, trade_date: date) -> DailySnapshot:
        self.calls += 1
        if self.fail:
            raise DataUnavailable("东财 clist 挂了")
        return DailySnapshot(
            trade_date=trade_date,
            bars=tuple(self.bars),
            pages=60,
            failed_pages=self.failed_pages,
            truncated=self.truncated,
            as_of=AFTER_CLOSE,
        )


class _Calendar:
    def __init__(self, trading: bool, prev: date = PREV_DAY) -> None:
        self.trading = trading
        self.prev = prev

    def is_trading_day(self, _day, *, today=None) -> bool:
        return self.trading

    def prev_trading_day(self, _day: date) -> date:
        return self.prev


class FakeCalendar:
    def __init__(self, trading: bool = True, prev: date = PREV_DAY) -> None:
        self.trading = trading
        self.prev = prev
        self.calls = 0

    async def get_calendar(self):
        self.calls += 1
        return _Calendar(self.trading, self.prev)


class FakeRepo:
    """内存仓储：presence / latest 随写入更新，用来模拟「第二轮续跑」。

    提交语义按真实 session 建模：upsert 先进 pending，`commit()` 才算落盘
    （`durable_rows`）；scope 异常退出时 pending 丢弃（等价 session_scope 的
    rollback），已提交的部分不动。`commits` 只数用例显式调的 `commit()`，
    不数 session_scope 退出时那次兜底提交。
    """

    def __init__(
        self,
        *,
        universe: list[str] | None = None,
        presence: dict[str, tuple[int, Decimal | None, Decimal, str | None]]
        | None = None,
        latest: dict[str, date] | None = None,
    ) -> None:
        self.universe = universe or []
        self.presence = dict(presence or {})
        self.latest = dict(latest or {})
        self.upserts: list[tuple[list[DailyBar], bool]] = []
        #: 与 `upserts` 一一对应：每批写入时用例传的 `source`（provenance 断言用）
        self.upsert_sources: list[str | None] = []
        self.commits = 0
        self.durable_rows = 0
        self.rolled_back_rows = 0
        self.pending_rows = 0

    @asynccontextmanager
    async def scope(self):
        try:
            yield self
        except BaseException:
            self.rolled_back_rows += self.pending_rows
            self.pending_rows = 0
            raise

    async def commit(self) -> None:
        self.commits += 1
        self.durable_rows += self.pending_rows
        self.pending_rows = 0

    async def active_security_codes(self) -> list[str]:
        return list(self.universe)

    async def kline_latest_dates(self, codes) -> dict[str, date]:
        return {code: self.latest[code] for code in codes if code in self.latest}

    async def kline_presence_on(self, trade_date: date):
        return dict(self.presence)

    async def upsert_kline_daily(
        self, bars, *, ingested_at, repair_zero=False, source=None
    ) -> int:
        rows = list(bars)
        self.upserts.append((rows, repair_zero))
        self.upsert_sources.append(source)
        self.pending_rows += len(rows)
        for bar in rows:
            self.presence[bar.code] = (
                bar.volume,
                bar.amount,
                bar.close,
                source,
            )
            if self.latest.get(bar.code, date.min) < bar.trade_date:
                self.latest[bar.code] = bar.trade_date
        return len(rows)


def _run(use_case: CollectDailyKline, **kwargs):
    params = {"beg": BEG, "end": DAY, "now": AFTER_CLOSE}
    params.update(kwargs)
    return asyncio.run(use_case.execute(**params))


# ---------------------------------------------------------------- 当日快照


def test_snapshot_none_disables_batch_snapshot_path():
    """`snapshot=None` 是显式 opt-out：不启用当日批量快照，只走逐只回补。

    容器在主源不是东财时会给 `snapshot=None`（没有等价的全市场 clist），
    语义是「没有这个能力」，不是「快照返回空」——不能报 daily_snapshot gap，
    也不能因此跳过逐只路径。
    """
    repo = FakeRepo(universe=["600000"], presence={}, latest={})
    source = FakeSource()
    use_case = CollectDailyKline(
        source, repo.scope, throttle=0, snapshot=None, calendar=FakeCalendar(True)
    )

    result = _run(use_case)

    assert result.snapshot == 0
    assert result.inserted == 1
    assert source.calls == ["600000"]
    assert not any(gap.startswith("daily_snapshot") for gap in result.gaps)


def test_snapshot_only_writes_missing_and_zero_rows():
    repo = FakeRepo(
        universe=["600000", "000001", "600999"],
        presence={
            "600000": (
                10000,
                Decimal(100000),
                Decimal("10.00"),
                "eastmoney",
            ),  # 已有正常行
            "000001": (0, Decimal(0), Decimal("9.90"), "eastmoney"),  # 0 值占位
        },
        # 库内 latest 与 presence 必须一致：有当日行（哪怕是 0 值占位）就说明 latest 已到 DAY；
        # 600999 当天没有行，latest 停在上一交易日，快照补上后不该再逐只请求。
        latest={"600000": DAY, "000001": DAY, "600999": PREV_DAY},
    )
    snapshot = FakeSnapshot([_bar("600000"), _bar("000001"), _bar("600999")])
    source = FakeSource()
    use_case = CollectDailyKline(
        source, repo.scope, throttle=0, snapshot=snapshot, calendar=FakeCalendar(True)
    )

    result = _run(use_case)

    assert snapshot.calls == 1
    assert len(repo.upserts) == 1
    written, repair_zero = repo.upserts[0]
    assert {bar.code for bar in written} == {"000001", "600999"}
    assert repair_zero is True  # 只有快照路径允许修 0 值占位
    assert result.snapshot == 2
    assert result.inserted == 2
    assert source.calls == []  # 快照覆盖当日，不再逐只
    assert result.pending == 0
    assert result.stopped is None


def test_snapshot_fills_tencent_null_amount_without_repairing_ohlc():
    repo = FakeRepo(
        universe=["600000", "600002"],
        presence={
            # 腾讯日线不返回成交额：amount=NULL 是正常形态，不是坏占位；
            # 但快照（东财）有官方 amount，存量行应「只补 amount」。
            "600000": (10000, None, Decimal("10.00"), "tencent"),
            # 东财行 amount=NULL 才是「本应有却没有」，走整行修复
            "600002": (10000, None, Decimal("10.00"), "eastmoney"),
        },
        # 历史已齐：只验证快照写路径，不再触发逐只回补
        latest={"600000": DAY, "600002": DAY},
    )
    snapshot = FakeSnapshot([_bar("600000"), _bar("600002")])
    use_case = CollectDailyKline(
        FakeSource(), repo.scope, throttle=0, snapshot=snapshot,
        calendar=FakeCalendar(True),
    )

    result = _run(use_case)

    assert [([bar.code for bar in rows], repair_zero) for rows, repair_zero in repo.upserts] == [
        (["600002"], True),   # 坏占位：整行修复
        (["600000"], False),  # 只缺成交额：默认 upsert 只补 amount
    ]
    assert result.snapshot == 2


def test_snapshot_does_not_fill_amount_when_snapshot_has_none():
    """快照本身没有 amount 时没有可补的值，腾讯行保持原样。"""
    repo = FakeRepo(
        universe=["600000"],
        presence={"600000": (10000, None, Decimal("10.00"), "tencent")},
        # 历史已齐：只验证快照写路径，不再触发逐只回补
        latest={"600000": DAY},
    )
    snapshot = FakeSnapshot([_bar("600000", amount=None)])
    use_case = CollectDailyKline(
        FakeSource(), repo.scope, throttle=0, snapshot=snapshot,
        calendar=FakeCalendar(True),
    )

    result = _run(use_case)

    assert repo.upserts == []
    assert result.snapshot == 0


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (None, True),  # 没有行，要补
        ((0, Decimal(100000), Decimal("10.00"), "eastmoney"), True),  # volume=0
        ((10000, Decimal(0), Decimal("10.00"), "eastmoney"), True),  # amount=0
        ((10000, None, Decimal("10.00"), "tencent"), False),  # 腾讯正常形态
        ((10000, None, Decimal("10.00"), "eastmoney"), True),  # 东财缺 amount
        ((10000, None, Decimal("10.00"), None), True),  # 未标源的历史行按东财口径
        ((10000, Decimal(100000), Decimal("10.00"), "tencent"), False),
        ((10000, None, Decimal(0), "tencent"), True),  # 腾讯行 close=0 仍是坏行
    ],
)
def test_zero_placeholder_is_source_aware(state, expected):
    assert _zero_placeholder(state) is expected


@pytest.mark.parametrize(
    ("state", "bar_amount", "expected"),
    [
        (None, "100000", False),  # 没有行：走坏占位修复，不是「只缺 amount」
        ((10000, None, Decimal("10.00"), "tencent"), "100000", True),
        ((10000, None, Decimal("10.00"), "tencent"), None, False),  # 快照也没有值
        ((10000, None, Decimal("10.00"), "eastmoney"), "100000", False),  # 走整行修复
        ((10000, Decimal(0), Decimal("10.00"), "tencent"), "100000", False),  # 0 值占位
        ((0, None, Decimal("10.00"), "tencent"), "100000", False),  # volume=0
        ((10000, None, Decimal(0), "tencent"), "100000", False),  # close=0
        ((10000, Decimal(100000), Decimal("10.00"), "tencent"), "100000", False),
    ],
)
def test_amount_gap_only_for_normal_rows_missing_amount(state, bar_amount, expected):
    assert _amount_gap(state, _bar("600000", amount=bar_amount)) is expected


def test_snapshot_write_respects_explicit_codes_scope():
    repo = FakeRepo(universe=["600000"])
    snapshot = FakeSnapshot([_bar("600000"), _bar("000001")])
    use_case = CollectDailyKline(
        FakeSource(), repo.scope, throttle=0, snapshot=snapshot,
        calendar=FakeCalendar(True),
    )

    _run(use_case, codes=["600000"])

    assert [bar.code for bar in repo.upserts[0][0]] == ["600000"]


def test_snapshot_rerun_is_idempotent_and_does_not_refetch():
    repo = FakeRepo(
        universe=["600000", "000001"],
        latest={"600000": PREV_DAY, "000001": PREV_DAY},  # 历史已到上一交易日
    )
    snapshot = FakeSnapshot([_bar("600000"), _bar("000001")])
    source = FakeSource()
    use_case = CollectDailyKline(
        source, repo.scope, throttle=0, snapshot=snapshot, calendar=FakeCalendar(True)
    )

    first = _run(use_case)
    second = _run(use_case)  # 模拟重启后同一批再跑一遍

    assert first.snapshot == 2
    assert second.snapshot == 0  # 库里已有正常行，一行都不写
    assert second.inserted == 0
    assert len(repo.upserts) == 1  # 第二轮没有写库调用
    assert source.calls == []  # 也没有逐只重拉
    assert second.pending == 0


def test_snapshot_not_used_intraday_and_half_bar_not_written():
    repo = FakeRepo(universe=["600000"])
    snapshot = FakeSnapshot([_bar("600000")])
    source = FakeSource({"600000": [_bar("600000")]})
    use_case = CollectDailyKline(
        source, repo.scope, throttle=0, snapshot=snapshot, calendar=FakeCalendar(True)
    )

    result = _run(use_case, now=INTRADAY)

    assert snapshot.calls == 0  # 盘中绝不拿「最新快照」冒充收盘价
    assert source.calls == ["600000"]  # 退回逐只
    assert result.skipped == 1  # 未收盘的当日 bar 不写
    assert repo.upserts == []
    assert result.inserted == 0


def test_snapshot_not_used_for_historical_end():
    repo = FakeRepo(universe=["600000"])
    snapshot = FakeSnapshot([_bar("600000", trade_date=DAY - timedelta(days=1))])
    use_case = CollectDailyKline(
        FakeSource(), repo.scope, throttle=0, snapshot=snapshot, calendar=FakeCalendar(True)
    )

    result = _run(use_case, end=DAY - timedelta(days=1))

    assert snapshot.calls == 0
    assert result.snapshot == 0


def test_snapshot_not_used_on_non_trading_day():
    repo = FakeRepo(universe=["600000"])
    snapshot = FakeSnapshot([_bar("600000")])
    use_case = CollectDailyKline(
        FakeSource(), repo.scope, throttle=0, snapshot=snapshot, calendar=FakeCalendar(False)
    )

    _run(use_case)

    assert snapshot.calls == 0


def test_snapshot_failure_falls_back_to_per_stock():
    repo = FakeRepo(universe=["600000", "000001"])
    snapshot = FakeSnapshot(fail=True)
    source = FakeSource()
    use_case = CollectDailyKline(
        source, repo.scope, throttle=0, snapshot=snapshot, calendar=FakeCalendar(True)
    )

    result = _run(use_case)

    assert any(gap.startswith("daily_snapshot:fetch_failed") for gap in result.gaps)
    assert source.calls == ["600000", "000001"]
    assert result.inserted == 2


def test_snapshot_partial_pages_are_reported_as_gap():
    repo = FakeRepo(universe=["600000", "000001"])
    snapshot = FakeSnapshot(
        [_bar("600000")], failed_pages=(7,), truncated=True
    )
    use_case = CollectDailyKline(
        FakeSource(), repo.scope, throttle=0, snapshot=snapshot, calendar=FakeCalendar(True)
    )

    result = _run(use_case)

    assert "daily_snapshot:partial:pages=60,failed=1,truncated=true" in result.gaps
    assert repo.upserts[0][0][0].code == "600000"


def test_stale_codes_reported_but_not_retried():
    repo = FakeRepo(
        universe=["600000", "600999"],
        latest={"600000": PREV_DAY, "600999": date(2026, 10, 1)},  # 600999 早就停牌/退市
    )
    snapshot = FakeSnapshot([_bar("600000")])
    source = FakeSource()
    use_case = CollectDailyKline(
        source, repo.scope, throttle=0, snapshot=snapshot, calendar=FakeCalendar(True)
    )

    result = _run(use_case)

    assert result.stale == 1
    assert any(gap.startswith("stale_kline:1") for gap in result.gaps)
    assert source.calls == []


def test_close_snapshot_does_not_swallow_historical_backfill():
    """issue #240：收盘后 beg < end == today 时，快照只能补当日那一根，不能把
    空库/历史不全的票从逐只回补队列里删掉。旧代码把所有快照票 `latest=end`，
    历史回补整段空转（只写当天一根）。"""
    repo = FakeRepo(
        universe=["600000", "000001", "600999"],
        # 600000 历史完整、只差当天；000001 有 11-17 之前的历史（窗口内缺口）；
        # 600999 空库（从无任何日线）——后两者都必须继续逐只回补。
        latest={"600000": PREV_DAY, "000001": date(2026, 11, 17)},
    )
    source = FakeSource(
        {
            "000001": [
                _bar("000001", trade_date=date(2026, 11, 17)),
                _bar("000001", trade_date=date(2026, 11, 18)),
                _bar("000001"),
            ],
            "600999": [
                _bar("600999", trade_date=date(2026, 11, 18)),
                _bar("600999"),
            ],
        }
    )
    snapshot = FakeSnapshot([_bar("600000"), _bar("000001"), _bar("600999")])
    use_case = CollectDailyKline(
        source, repo.scope, throttle=0, snapshot=snapshot, calendar=FakeCalendar(True)
    )

    result = _run(use_case)

    assert snapshot.calls == 1
    assert result.snapshot == 3  # 当日快照仍然使用
    assert source.calls == ["000001", "600999"]  # 空库 + 历史不全都继续逐只补
    assert result.pending == 2
    assert result.stale == 0  # 「空库」不是停牌，不能记 stale 后跳过
    history_written = {
        (bar.code, bar.trade_date)
        for rows, _ in repo.upserts
        for bar in rows
        if bar.trade_date < DAY
    }
    assert ("000001", date(2026, 11, 17)) in history_written
    assert ("600999", date(2026, 11, 18)) in history_written


def test_snapshot_fills_today_without_refetching_complete_codes():
    """保留原设计意图：只差当天一根的票由快照补，不重复逐只请求/重复写。"""
    repo = FakeRepo(
        universe=["600000", "000001"],
        latest={"600000": PREV_DAY, "000001": PREV_DAY},
    )
    snapshot = FakeSnapshot([_bar("600000"), _bar("000001")])
    source = FakeSource()
    use_case = CollectDailyKline(
        source, repo.scope, throttle=0, snapshot=snapshot, calendar=FakeCalendar(True)
    )

    result = _run(use_case)

    assert result.snapshot == 2
    assert source.calls == []
    assert result.pending == 0
    assert len(repo.upserts) == 1  # 只有快照那一次写
    assert {bar.code for bar in repo.upserts[0][0]} == {"600000", "000001"}
    assert {bar.trade_date for bar in repo.upserts[0][0]} == {DAY}


# ---------------------------------------------------------------- 预算 / 续跑


def test_budget_stops_on_injected_clock_and_leaves_pending():
    repo = FakeRepo(universe=["600000", "000001"])
    source = FakeSource()
    ticks = iter(range(100))

    use_case = CollectDailyKline(source, repo.scope, throttle=0, clock=lambda: next(ticks))

    result = _run(use_case, budget_seconds=2)

    assert result.stopped == "budget"
    assert result.fetched == 1  # 第一只取完，第二只开跑前到预算
    assert result.pending == 2
    assert source.calls == ["600000"]


def test_per_stock_only_fetches_codes_behind_end():
    repo = FakeRepo(
        universe=["600000", "000001", "600999"],
        latest={"600000": DAY},  # 已齐
        presence={
            "600000": (10000, Decimal(100000), Decimal("10.00"), "eastmoney")
        },
    )
    source = FakeSource()
    use_case = CollectDailyKline(source, repo.scope, throttle=0)

    result = _run(use_case)

    # 已齐的 600000 不再逐只请求（旧行为会白跑一遍上游换 0 行新数据）
    assert source.calls == ["000001", "600999"]
    assert result.pending == 2


def test_refresh_current_opt_in_requeues_complete_codes():
    """刷新已齐票是显式能力（默认关）：`refresh_current=True` 才排到队尾。"""
    repo = FakeRepo(universe=["600000", "000001"], latest={"600000": DAY})
    source = FakeSource()

    result = _run(CollectDailyKline(source, repo.scope, throttle=0), refresh_current=True)

    assert source.calls == ["000001", "600000"]  # backlog 优先，已齐的排最后
    assert result.pending == 1


# ---------------------------------------------------------------- 分批提交（可中断可重跑）


def test_commit_every_one_commits_after_each_batch():
    repo = FakeRepo(universe=[f"{i:06d}" for i in range(1, 7)])  # 6 只、2 行/批 → 3 批
    use_case = CollectDailyKline(
        FakeSource(), repo.scope, throttle=0, batch_rows=2, commit_every=1
    )

    result = _run(use_case)

    assert result.inserted == 6
    # +1：读阶段（universe/latest）结束先提交一次，之后才进上游 I/O
    assert repo.commits == 4  # commit_every=1 → 批次数 + 读阶段一次
    assert repo.durable_rows == 6
    assert repo.pending_rows == 0


def test_commit_every_three_groups_batches():
    repo = FakeRepo(universe=[f"{i:06d}" for i in range(1, 8)])  # 7 只、2 行/批 → 2/2/2/1
    use_case = CollectDailyKline(
        FakeSource(), repo.scope, throttle=0, batch_rows=2, commit_every=3
    )

    result = _run(use_case)

    assert result.inserted == 7
    # ceil(4/3)：第 3 批一次 + 收尾零头批一次；+1 读阶段
    assert repo.commits == 3
    assert repo.durable_rows == 7  # 收尾批也必须落盘


def test_default_commit_every_commits_every_batch():
    # 默认值必须是 1：调大就等于把「可中断可重跑」又还回去了
    repo = FakeRepo(universe=["600000", "000001", "600002", "600003"])
    use_case = CollectDailyKline(FakeSource(), repo.scope, throttle=0, batch_rows=1)

    result = _run(use_case)

    assert use_case._commit_every == 1
    assert result.inserted == 4
    assert repo.commits == 5  # 4 批 + 读阶段一次


class _SourceTaggingSource(FakeSource):
    """按代码切成不同源：模拟 routed 模式下逐只切源。"""

    def __init__(self, sources: dict[str, str]) -> None:
        super().__init__()
        self.sources = sources

    async def get_daily_kline(self, code: str, beg: date, end: date):
        note_source(self.sources[code])
        return await super().get_daily_kline(code, beg, end)


def test_mixed_sources_write_each_row_with_its_own_source():
    repo = FakeRepo(universe=["600000", "000001", "600002"])
    source = _SourceTaggingSource(
        {"600000": "tencent", "000001": "eastmoney", "600002": "tencent"}
    )
    # 批次阈值调大：三行本会落进同一批，旧实现会把整批标成最后一颗票（600002）的源
    use_case = CollectDailyKline(source, repo.scope, throttle=0, batch_rows=10)

    result = _run(use_case)

    assert result.inserted == 3
    # 按源分组写，每批只含一个源的行
    assert repo.upsert_sources == ["tencent", "eastmoney"]
    rows_by_source = {
        src: sorted(bar.code for bar in rows)
        for (rows, _repair_zero), src in zip(repo.upserts, repo.upsert_sources)
    }
    assert rows_by_source == {
        "tencent": ["600000", "600002"],
        "eastmoney": ["000001"],
    }


def test_source_switch_flushes_before_accumulating_more_rows():
    # 每源各 1 行、批阈值 2：切源即分组，不会把 A 源的行攒到 B 源名下
    repo = FakeRepo(universe=["600000", "000001", "600002", "600003"])
    source = _SourceTaggingSource(
        {
            "600000": "tencent",
            "000001": "eastmoney",
            "600002": "tencent",
            "600003": "eastmoney",
        }
    )
    use_case = CollectDailyKline(source, repo.scope, throttle=0, batch_rows=2)

    _run(use_case)

    for (rows, _repair_zero), src in zip(repo.upserts, repo.upsert_sources):
        assert {bar.code for bar in rows} == {bar.code for bar in rows}
        assert all(
            (bar.code in ("600000", "600002")) == (src == "tencent") for bar in rows
        )


class _KilledSource(FakeSource):
    """取到 fail_at 时抛 CancelledError：模拟进程被杀/任务取消。

    用 BaseException 而不是普通异常，是因为循环里 `except Exception` 会把单只
    失败吞成 gap——那样测不到「中途死掉时已提交的批次还在」。
    """

    def __init__(self, fail_at: str) -> None:
        super().__init__()
        self.fail_at = fail_at

    async def get_daily_kline(self, code: str, beg: date, end: date):
        if code == self.fail_at:
            raise asyncio.CancelledError
        return await super().get_daily_kline(code, beg, end)


def test_committed_batches_survive_a_kill():
    # 1 行/批、2 批才提交一次：第 2 批落盘后（2 行已提交），第 3 批还在事务里就被杀
    repo = FakeRepo(universe=[f"{i:06d}" for i in range(1, 6)])
    use_case = CollectDailyKline(
        _KilledSource("000004"),
        repo.scope,
        throttle=0,
        batch_rows=1,
        commit_every=2,
    )

    with pytest.raises(asyncio.CancelledError):
        _run(use_case)

    assert repo.commits == 2  # 读阶段一次 + 第 2 批一次
    assert repo.durable_rows == 2  # 已提交的两批不回滚
    assert repo.rolled_back_rows == 1  # 事务里没提交的那批随回滚消失


# ---------------------------------------------------------------- 快照解析 / 分页


def test_parse_snapshot_row_converts_units():
    bar = parse_daily_snapshot_row(
        {
            "f12": "600000",
            "f14": "浦发银行",
            "f2": "10.00",
            "f3": "1.23",
            "f5": "1200",
            "f6": "1200000",
            "f15": "10.20",
            "f16": "9.80",
            "f17": "9.90",
            "f18": "9.88",
        },
        trade_date=DAY,
        as_of=AFTER_CLOSE,
        ingested_at=AFTER_CLOSE,
    )

    assert bar is not None
    assert bar.volume == 120000  # 手 → 股
    assert bar.amount == Decimal(1200000)
    assert bar.change_pct == Decimal("0.0123")  # 百分数 → 比例
    assert bar.close == Decimal("10.00")


@pytest.mark.parametrize(
    "overrides",
    [
        {"f5": "0"},  # 停牌无成交
        {"f2": "0"},  # 价格缺失
        {"f17": "-"},  # 今开缺失
        {"f12": "60000"},  # 非 6 位代码
    ],
)
def test_parse_snapshot_row_drops_bad_rows(overrides):
    item = {
        "f12": "600000",
        "f2": "10.00",
        "f3": "1.23",
        "f5": "1200",
        "f6": "1200000",
        "f15": "10.20",
        "f16": "9.80",
        "f17": "9.90",
    }
    item.update(overrides)

    assert parse_daily_snapshot_row(
        item, trade_date=DAY, as_of=AFTER_CLOSE, ingested_at=AFTER_CLOSE
    ) is None


def _snapshot_item(i: int) -> dict:
    return {
        "f12": f"{i:06d}",
        "f14": f"股票{i}",
        "f2": "10.00",
        "f3": "1.23",
        "f5": "100",
        "f6": "100000",
        "f15": "10.20",
        "f16": "9.80",
        "f17": "9.90",
        "f18": "9.88",
    }


def test_snapshot_adapter_paginates_over_100_per_page():
    seen_pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["pn"])
        seen_pages.append(page)
        start = (page - 1) * 100 + 1
        rows = [_snapshot_item(i) for i in range(start, min(start + 100, 251))]
        return httpx.Response(200, json={"data": {"total": 250, "diff": rows}})

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            adapter = EastmoneyDailySnapshotAdapter(client, page_delay=0)
            return await adapter.get_daily_snapshot(DAY)

    snapshot = asyncio.run(run())

    assert seen_pages == [1, 2, 3]
    assert snapshot.pages == 3
    assert len(snapshot.bars) == 250
    assert snapshot.bars[0].volume == 10000
    assert snapshot.failed_pages == ()
    assert snapshot.truncated is False


# ---------------------------------------------------------------- 仓储


class _FakeExecuteResult:
    rowcount = 1


class _RecordingSession:
    def __init__(self) -> None:
        self.statements: list[str] = []
        self.commits = 0

    async def execute(self, stmt):
        self.statements.append(str(stmt.compile(dialect=postgresql.dialect())))
        return _FakeExecuteResult()

    async def commit(self) -> None:
        self.commits += 1


def test_repository_commit_delegates_to_session() -> None:
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    asyncio.run(repo.commit())

    assert session.commits == 1


def test_repository_repair_zero_only_updates_placeholder_rows():
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    written = asyncio.run(
        repo.upsert_kline_daily(
            [_bar("600000")], ingested_at=AFTER_CLOSE, repair_zero=True
        )
    )

    assert written == 1
    statement = session.statements[0]
    assert "ON CONFLICT (code, trade_date) DO UPDATE" in statement
    assert "kline_daily.volume = " in statement
    assert "kline_daily.amount IS NULL" in statement
    assert "kline_daily.close = " in statement


def test_repository_default_upsert_only_fills_missing_amount():
    """P5.4：默认不再 DO NOTHING——只把 NULL amount 补成有值，不覆盖其它列。"""
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    asyncio.run(repo.upsert_kline_daily([_bar("600000")], ingested_at=AFTER_CLOSE))

    statement = session.statements[0]
    assert "ON CONFLICT (code, trade_date) DO UPDATE" in statement
    assert "SET amount = excluded.amount" in statement
    assert "kline_daily.amount IS NULL" in statement
    assert "excluded.amount IS NOT NULL" in statement
    # 混源 OHLC 口径一致，差异只在 amount：其它列一根都不许动
    assert "kline_daily.open = " not in statement
    assert "kline_daily.high = " not in statement
    assert "kline_daily.low = " not in statement
    assert "kline_daily.close = " not in statement
    assert "kline_daily.volume = " not in statement
    assert "kline_daily.change_pct = " not in statement
    assert "kline_daily.source = " not in statement


# ---------------------------------------------------------------- 节流参数（issue #240 附带）


def test_execute_throttle_override_applies_between_codes(monkeypatch):
    """CLI 的 `--throttle` 必须真的生效：用例构造时默认 0，本次调用覆盖为 0.25。"""
    sleeps: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(
        "app.marketdata.application.collect_daily_kline.asyncio.sleep", _fake_sleep
    )
    repo = FakeRepo(universe=["600000", "000001"])
    use_case = CollectDailyKline(FakeSource(), repo.scope, throttle=0)

    _run(use_case, throttle=0.25)

    assert sleeps == [0.25]  # 两只票之间睡一次，最后一票后不再睡


def test_bootstrap_history_forwards_throttle_to_collector(monkeypatch):
    """`scripts/bootstrap_history --throttle` 不能再只用于 dry-run 估算。"""
    import scripts.bootstrap_history as bootstrap

    captured: dict = {}

    class _Collector:
        async def execute(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                to_payload=lambda: {"inserted": 1},
                gaps=[],
                inserted=1,
                fetched=1,
            )

    class _Container:
        def __init__(self, settings):
            self.collect_daily_kline = _Collector()

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

    monkeypatch.setattr(bootstrap, "MarketDataContainer", _Container)
    args = bootstrap._parse_args(
        ["--years", "1", "--codes", "600000", "--throttle", "0.25"]
    )

    code = asyncio.run(bootstrap._run(args))

    assert code == 0
    assert captured["throttle"] == 0.25


# ---------------------------------------------------------------- force / 日历不可用（P0.2）


class _FlakyCalendar:
    """第一次能取到日历（快照分支进入），第二次失败（拿不到上一交易日）。"""

    def __init__(self, trading: bool = True, prev: date = PREV_DAY) -> None:
        self.trading = trading
        self.prev = prev
        self.calls = 0

    async def get_calendar(self):
        self.calls += 1
        if self.calls >= 2:
            raise RuntimeError("calendar down")
        return _Calendar(self.trading, self.prev)


def test_force_refetches_old_wound_library():
    """旧伤库的**真实形状**：每只只有当天（`latest == end`）一行，历史全空。

    非 force 会被快照优化排除（快照里有、latest 不早于 end）；force 必须全部逐只回补。
    """
    history = {
        "600000": [
            _bar("600000", trade_date=date(2026, 11, 18)),
            _bar("600000"),
        ],
        "000001": [
            _bar("000001", trade_date=date(2026, 11, 18)),
            _bar("000001"),
        ],
    }
    repo = FakeRepo(
        universe=["600000", "000001"],
        # 旧版 bootstrap 快照把当天那一行写上、历史没补：latest 就是 end
        presence={
            "600000": (10000, Decimal(100000), Decimal("10.00"), "eastmoney"),
            "000001": (10000, Decimal(100000), Decimal("10.00"), "eastmoney"),
        },
        latest={"600000": DAY, "000001": DAY},
    )
    source = FakeSource(history)
    use_case = CollectDailyKline(
        source,
        repo.scope,
        throttle=0,
        snapshot=FakeSnapshot([_bar("600000"), _bar("000001")]),
        calendar=FakeCalendar(True),
    )

    normal = _run(use_case)

    assert normal.pending == 0
    assert source.calls == []  # 非 force：documented 现状，latest >= end 不逐只

    repo2 = FakeRepo(
        universe=["600000", "000001"],
        presence={
            "600000": (10000, Decimal(100000), Decimal("10.00"), "eastmoney"),
            "000001": (10000, Decimal(100000), Decimal("10.00"), "eastmoney"),
        },
        latest={"600000": DAY, "000001": DAY},
    )
    source2 = FakeSource(history)
    forced = CollectDailyKline(
        source2,
        repo2.scope,
        throttle=0,
        snapshot=FakeSnapshot([_bar("600000"), _bar("000001")]),
        calendar=FakeCalendar(True),
    )

    result = _run(forced, force=True)

    assert result.pending == 2, "force 必须绕过 latest >= end 的过滤"
    assert source2.calls == ["000001", "600000"]
    written = {(bar.code, bar.trade_date) for rows, _ in repo2.upserts for bar in rows}
    assert ("600000", date(2026, 11, 18)) in written
    assert ("000001", date(2026, 11, 18)) in written


def test_force_budget_interrupt_resumes_from_queue_head():
    """force 下预算中断：快照写当天后停在队列中段，下一轮仍要续补（latest 已到 end 也不能漏）。"""
    repo = FakeRepo(
        universe=["600000", "000001", "600999"],
        latest={"600000": DAY, "000001": DAY, "600999": DAY},
    )
    source = FakeSource()
    ticks = iter(range(100))

    use_case = CollectDailyKline(
        source,
        repo.scope,
        throttle=0,
        snapshot=FakeSnapshot([_bar("600000"), _bar("000001"), _bar("600999")]),
        calendar=FakeCalendar(True),
        clock=lambda: next(ticks),
    )

    first = _run(use_case, force=True, budget_seconds=2)

    assert first.stopped == "budget"
    assert first.snapshot == 3  # 快照写了当天
    assert first.pending == 3
    assert len(source.calls) == 1  # 只逐只拉了一只就被预算截断

    forced = CollectDailyKline(
        source,
        repo.scope,
        throttle=0,
        snapshot=FakeSnapshot([_bar("600000"), _bar("000001"), _bar("600999")]),
        calendar=FakeCalendar(True),
    )
    second = _run(forced, force=True)

    assert second.pending == 3
    assert len(source.calls) == 4, "下一轮仍从队列头开始，三只全部续补"


def test_calendar_unavailable_does_not_skip_any_latest_below_end():
    """拿不到上一交易日时，不得用「只差当天」或 stale 优化跳过任何 latest < end 的票。"""
    repo = FakeRepo(
        universe=["600000", "600999"],
        latest={"600000": PREV_DAY, "600999": date(2026, 10, 1)},
    )
    source = FakeSource()
    use_case = CollectDailyKline(
        source,
        repo.scope,
        throttle=0,
        snapshot=FakeSnapshot([_bar("600000")]),
        calendar=_FlakyCalendar(),
    )

    result = _run(use_case)

    assert source.calls == ["600000", "600999"]
    assert result.pending == 2
    assert result.stale == 0


def test_bootstrap_history_defaults_to_force_and_no_force_is_available(monkeypatch):
    import scripts.bootstrap_history as bootstrap

    assert bootstrap._parse_args([]).force is True
    assert bootstrap._parse_args(["--no-force"]).force is False

    captured: dict = {}

    class _Collector:
        async def execute(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                to_payload=lambda: {"inserted": 1}, gaps=[], inserted=1, fetched=1
            )

    class _Container:
        def __init__(self, settings):
            self.collect_daily_kline = _Collector()

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

    monkeypatch.setattr(bootstrap, "MarketDataContainer", _Container)
    asyncio.run(bootstrap._run(bootstrap._parse_args(["--years", "1", "--codes", "600000"])))

    assert captured["force"] is True


# ---------------------------------------------------------------- 事务保活（2026-12-04 现场）


class _AlwaysDeadSource:
    """一只都取不到：东财整段限流时逐只循环会空转完整轮。"""

    def __init__(self) -> None:
        self.calls = 0

    async def get_daily_kline(self, code: str, beg: date, end: date):
        self.calls += 1
        raise DataUnavailable("kline/get（eastmoney 冷却中）")


def test_read_phase_commits_before_upstream_io():
    """上游 I/O 前必须先把读事务提交掉：否则源一挂就是十几分钟 idle in transaction。"""
    repo = FakeRepo(universe=["600000", "000001"])
    commits_at_fetch: list[int] = []

    class _ProbeSource(_AlwaysDeadSource):
        async def get_daily_kline(self, code, beg, end):
            commits_at_fetch.append(repo.commits)
            return await super().get_daily_kline(code, beg, end)

    use_case = CollectDailyKline(_ProbeSource(), repo.scope, throttle=0)
    _run(use_case)

    assert commits_at_fetch and commits_at_fetch[0] >= 1


def test_keepalive_commits_when_source_returns_nothing(monkeypatch):
    """一只都写不出（上游全挂）时，也要按墙钟保活提交，不能把事务挂满整轮。"""
    ticks = iter(range(0, 100000, 30))  # 每次推进 30s
    monkeypatch.setattr(
        "app.marketdata.application.collect_daily_kline.time_module.monotonic",
        lambda: next(ticks),
    )
    repo = FakeRepo(universe=[f"{i:06d}" for i in range(1, 6)])

    use_case = CollectDailyKline(_AlwaysDeadSource(), repo.scope, throttle=0)
    result = _run(use_case)

    assert result.inserted == 0
    assert repo.commits >= 2  # 读阶段 1 次 + 保活提交
