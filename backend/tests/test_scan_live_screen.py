"""S2：盘中箱体突破扫描用例（纯离线，假 port）。

覆盖三件事：

- 形态口径：C1 严格大于、C2–C6 阈值、缺值不放行；
- 一拍流程：箱体 → 快照 → 命中落库 → 只发未发布事件 → 回写；
- 闸门与降级：非连续竞价 / 09:35 前 / 非交易日 / T-1 未定格 / 上游整批失败，
  都返回 `ran=False`，不打上游、不写表、不发事件。

真库落库行为由 S1 的 `test_screen_live.py` 覆盖；这里全部用假实现，不需要库。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any

from app.analysis.application.scan_live_screen import (
    EVENT_TYPE,
    ScanLiveScreen,
)
from app.analysis.domain.live_patterns import (
    LiveScreenRow,
    LiveThresholds,
    evaluate_box_breakout_20,
)
from app.analysis.domain.live_screen import (
    LiveScreenHistory,
    LiveScreenHistoryRow,
    LiveScreenHit,
)
from app.marketdata.domain.models import LiveScreenQuote, LiveScreenQuoteBatch
from app.shared.events.domain.models import NewEvent
from app.shared.infra.calendar import TradingCalendar
from app.shared.kernel.errors import DataUnavailable

CN = timezone(timedelta(hours=8))
TODAY = date(2024, 3, 5)
MOMENT = datetime(2024, 3, 5, 10, 0, tzinfo=CN)
BOX_HIGH = Decimal("10.00")


def _business_days(end: date, count: int) -> list[date]:
    days: list[date] = []
    day = end
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    return sorted(days)


CALENDAR = TradingCalendar(tuple(_business_days(TODAY, 30)))
PREV = CALENDAR.prev_trading_day(TODAY)
WINDOW = CALENDAR.trading_days_between(CALENDAR.shift(PREV, -19), PREV)


def _row(code: str = "600000", **overrides: Any) -> LiveScreenHistoryRow:
    values: dict[str, Any] = {
        "code": code,
        "name": "浦发银行",
        "is_st": False,
        "box_high": BOX_HIGH,
        "box_low": Decimal("8.00"),
        "box_amp": Decimal("0.25"),
        "bars": 20,
    }
    values.update(overrides)
    return LiveScreenHistoryRow(**values)


def _history(*rows: LiveScreenHistoryRow, short: int = 0) -> LiveScreenHistory:
    return LiveScreenHistory(
        rows=rows or (_row(),), trade_dates=WINDOW, short_bars=short
    )


def _quote(
    code: str = "600000",
    *,
    price: object = "10.50",
    volume_ratio: object | None = "1.8",
    amount: object = "20000000",
    as_of: datetime = MOMENT,
) -> LiveScreenQuote:
    return LiveScreenQuote(
        code=code,
        name="浦发银行",
        price=Decimal(str(price)) if price is not None else None,
        change_pct=Decimal("5.00"),
        prev_close=BOX_HIGH,
        volume=1_000_000,
        amount=Decimal(str(amount)),
        volume_ratio=(
            Decimal(str(volume_ratio)) if volume_ratio is not None else None
        ),
        as_of=as_of,
    )


def _batch(*rows: LiveScreenQuote, failed: int = 0) -> LiveScreenQuoteBatch:
    return LiveScreenQuoteBatch(
        rows=tuple(rows),
        requested=1,
        failed_batches=failed,
        as_of_stats=tuple(row.as_of for row in rows if row.as_of is not None) or (MOMENT,),
    )


class FakeCalendar:
    def __init__(self, calendar: TradingCalendar = CALENDAR) -> None:
        self._calendar = calendar

    async def get_calendar(self) -> TradingCalendar:
        return self._calendar


class FakeHistory:
    def __init__(self, history: LiveScreenHistory, latest: date | None = PREV) -> None:
        self.history = history
        self.latest = latest
        self.loaded: list[date] = []

    async def latest_trade_date(self) -> date | None:
        return self.latest

    async def load(self, prev_trade_dates: list[date]) -> LiveScreenHistory:
        self.loaded = list(prev_trade_dates)
        return self.history


class FakeQuotes:
    def __init__(self, batch: LiveScreenQuoteBatch | Exception) -> None:
        self.batch = batch
        self.calls: list[tuple[str, ...]] = []

    async def execute(self, codes: tuple[str, ...]) -> LiveScreenQuoteBatch:
        self.calls.append(tuple(codes))
        if isinstance(self.batch, Exception):
            raise self.batch
        return self.batch


class FakeStore:
    def __init__(self, unpublished: list[LiveScreenHit] | None = None) -> None:
        self.upserted: list[LiveScreenHit] = []
        self.unpublished = list(unpublished or [])
        self.marked: list[tuple[date, str, list[str]]] = []

    async def upsert(self, row: LiveScreenHit) -> None:
        self.upserted.append(row)

    async def list_unpublished(self, trade_date: date, pattern: str) -> list[LiveScreenHit]:
        return [hit for hit in self.unpublished if hit.trade_date == trade_date]

    async def mark_published(
        self,
        trade_date: date,
        pattern: str,
        codes: list[str],
        *,
        published_at: datetime | None = None,
    ) -> int:
        self.marked.append((trade_date, pattern, list(codes)))
        self.unpublished = [hit for hit in self.unpublished if hit.code not in codes]
        return len(codes)


class FakePublisher:
    def __init__(self, created: bool = True) -> None:
        self.created = created
        self.events: list[NewEvent] = []

    async def execute(self, event: NewEvent, *, now: datetime | None = None, commit: bool = True) -> Any:
        self.events.append(event)
        return type("Receipt", (), {"created": self.created})()


def _scanner(
    *,
    history: FakeHistory | None = None,
    quotes: FakeQuotes | None = None,
    store: FakeStore | None = None,
    publisher: FakePublisher | None = None,
    calendar: FakeCalendar | None = None,
    start: time = time(9, 35),
) -> ScanLiveScreen:
    return ScanLiveScreen(
        history or FakeHistory(_history()),
        quotes or FakeQuotes(_batch(_quote())),
        store or FakeStore(),
        publisher or FakePublisher(),
        calendar or FakeCalendar(),
        start=start,
    )


# ------------------------------------------------------------ 形态口径


def test_box_breakout_requires_strictly_above_box_high() -> None:
    thresholds = LiveThresholds()
    at_high = LiveScreenRow(
        code="600000",
        name="浦发银行",
        is_st=False,
        box_high=BOX_HIGH,
        box_low=Decimal(8),
        box_amp=Decimal("0.25"),
        price=BOX_HIGH,
        volume_ratio=Decimal("1.8"),
        amount=Decimal(20000000),
    )
    assert evaluate_box_breakout_20(at_high, thresholds) is None
    assert evaluate_box_breakout_20(replace(at_high, price=Decimal("10.01")), thresholds)


def test_box_breakout_thresholds_and_missing_values() -> None:
    thresholds = LiveThresholds()
    base = LiveScreenRow(
        code="600000",
        name="浦发银行",
        is_st=False,
        box_high=BOX_HIGH,
        box_low=Decimal(8),
        box_amp=Decimal("0.10"),
        price=Decimal("10.50"),
        volume_ratio=Decimal("1.5"),
        amount=Decimal(10000000),
    )
    assert evaluate_box_breakout_20(base, thresholds)  # 边界值放行
    assert evaluate_box_breakout_20(replace(base, volume_ratio=Decimal("1.49")), thresholds) is None
    assert evaluate_box_breakout_20(replace(base, volume_ratio=None), thresholds) is None
    assert evaluate_box_breakout_20(replace(base, box_amp=Decimal("0.029")), thresholds) is None
    assert evaluate_box_breakout_20(replace(base, box_amp=Decimal("0.251")), thresholds) is None
    assert evaluate_box_breakout_20(replace(base, amount=Decimal(9999999)), thresholds) is None
    assert evaluate_box_breakout_20(replace(base, amount=None), thresholds) is None
    assert evaluate_box_breakout_20(replace(base, price=None), thresholds) is None
    assert evaluate_box_breakout_20(replace(base, price=Decimal(0)), thresholds) is None
    assert evaluate_box_breakout_20(replace(base, is_st=True), thresholds) is None
    assert evaluate_box_breakout_20(
        replace(base, is_st=True), replace(thresholds, include_st=True)
    )


def test_thresholds_reject_inverted_amp_range() -> None:
    try:
        LiveThresholds(box_amp_min=Decimal("0.3"), box_amp_max=Decimal("0.2"))
    except ValueError:
        pass
    else:  # pragma: no cover - 明确失败信息
        raise AssertionError("min > max 应该报错")


# ------------------------------------------------------------ 一拍流程


async def test_scan_upserts_and_publishes_unpublished_hits() -> None:
    hit = LiveScreenHit(
        trade_date=TODAY,
        pattern="box_breakout_20",
        code="600000",
        name="浦发银行",
        price=Decimal("10.50"),
        box_high=BOX_HIGH,
        first_seen_at=MOMENT,
        last_seen_at=MOMENT,
        as_of=MOMENT,
        ingested_at=MOMENT,
    )
    store = FakeStore([hit])
    publisher = FakePublisher()
    scanner = _scanner(store=store, publisher=publisher)

    outcome = await scanner.execute(now=MOMENT)

    assert outcome.ran and outcome.hits == 1
    assert outcome.coverage.requested == 1
    assert outcome.coverage.quotes == 1
    assert len(store.upserted) == 1
    assert store.upserted[0].code == "600000"
    assert store.upserted[0].break_pct == Decimal("0.0500")
    assert [event.type for event in publisher.events] == [EVENT_TYPE]
    assert publisher.events[0].dedupe_key == f"screen:box_breakout_20:{TODAY}:600000"
    assert publisher.events[0].origin == "scheduler"
    assert publisher.events[0].subject_type == "stock"
    assert store.marked == [(TODAY, "box_breakout_20", ["600000"])]


async def test_second_tick_does_not_republish_published_hits() -> None:
    store = FakeStore([])  # 上一拍已 mark_published
    publisher = FakePublisher()
    scanner = _scanner(store=store, publisher=publisher)

    outcome = await scanner.execute(now=MOMENT)

    assert outcome.ran and outcome.hits == 1  # 仍会命中并刷新 last_seen
    assert publisher.events == []
    assert store.marked == []


async def test_dedupe_false_keeps_row_for_next_tick() -> None:
    hit = LiveScreenHit(
        trade_date=TODAY,
        pattern="box_breakout_20",
        code="600000",
        name="浦发银行",
        price=Decimal("10.50"),
        box_high=BOX_HIGH,
        first_seen_at=MOMENT,
        last_seen_at=MOMENT,
        as_of=MOMENT,
        ingested_at=MOMENT,
    )
    store = FakeStore([hit])
    publisher = FakePublisher(created=False)  # 事件中心判定重复，不重复入队
    scanner = _scanner(store=store, publisher=publisher)

    await scanner.execute(now=MOMENT)

    assert len(publisher.events) == 1
    assert store.marked == []  # 不标记 → 下一拍继续尝试


async def test_missing_volume_ratio_never_hits_and_is_reported() -> None:
    store = FakeStore()
    scanner = _scanner(
        quotes=FakeQuotes(_batch(_quote(volume_ratio=None))), store=store
    )

    outcome = await scanner.execute(now=MOMENT)

    assert outcome.ran and outcome.hits == 0
    assert store.upserted == []
    assert outcome.gaps["screen_live.volume_ratio_missing"] == 1


async def test_history_short_is_reported() -> None:
    scanner = _scanner(history=FakeHistory(_history(short=7)))

    outcome = await scanner.execute(now=MOMENT)

    assert outcome.coverage.history_short == 7
    assert outcome.gaps["screen_live.history_short"] == 7


async def test_low_coverage_is_reported_but_hits_still_written() -> None:
    batch = LiveScreenQuoteBatch(
        rows=(_quote(code="600000"),), requested=10, failed_batches=2, as_of_stats=(MOMENT,)
    )
    store = FakeStore()
    history = _history(*[_row(code=f"60000{index}") for index in range(10)])
    scanner = _scanner(history=FakeHistory(history), quotes=FakeQuotes(batch), store=store)

    outcome = await scanner.execute(now=MOMENT)

    assert outcome.ran and outcome.hits == 1
    assert outcome.coverage.ratio == 0.1
    assert outcome.gaps["screen_live.coverage_low"] is True
    assert outcome.gaps["screen_live.quote_batch_failed"] == 2


# ------------------------------------------------------------ 闸门与降级


async def test_skip_outside_continuous_session() -> None:
    quotes = FakeQuotes(_batch(_quote()))
    scanner = _scanner(quotes=quotes)
    outcome = await scanner.execute(
        now=datetime(2024, 3, 5, 12, 0, tzinfo=CN)
    )
    assert outcome.ran is False
    assert outcome.skipped == "outside_continuous_session"
    assert quotes.calls == []


async def test_skip_before_start() -> None:
    quotes = FakeQuotes(_batch(_quote()))
    scanner = _scanner(quotes=quotes)
    outcome = await scanner.execute(
        now=datetime(2024, 3, 5, 9, 33, tzinfo=CN)
    )
    assert outcome.skipped == "before_start"
    assert quotes.calls == []


async def test_skip_non_trading_day() -> None:
    quotes = FakeQuotes(_batch(_quote()))
    scanner = _scanner(quotes=quotes)
    outcome = await scanner.execute(
        now=datetime(2024, 3, 9, 10, 0, tzinfo=CN)
    )
    assert outcome.skipped == "not_trading_day"
    assert quotes.calls == []


async def test_skip_when_prev_bar_not_settled() -> None:
    quotes = FakeQuotes(_batch(_quote()))
    scanner = _scanner(history=FakeHistory(_history(), latest=PREV - timedelta(days=1)), quotes=quotes)
    outcome = await scanner.execute(now=MOMENT)
    assert outcome.skipped == "prev_bar_stale"
    assert outcome.gaps["screen_live.prev_bar_stale"] == (PREV - timedelta(days=1)).isoformat()
    assert quotes.calls == []


async def test_skip_when_upstream_batch_unavailable() -> None:
    store = FakeStore()
    scanner = _scanner(
        quotes=FakeQuotes(DataUnavailable("盘中选股快照批量取数整批缺失")), store=store
    )
    outcome = await scanner.execute(now=MOMENT)
    assert outcome.skipped == "data_unavailable"
    assert store.upserted == []
    assert "screen_live.quote_batch_failed" in outcome.gaps


async def test_skip_when_calendar_is_short() -> None:
    short_calendar = TradingCalendar(tuple(_business_days(TODAY, 5)))
    quotes = FakeQuotes(_batch(_quote()))
    scanner = _scanner(calendar=FakeCalendar(short_calendar), quotes=quotes)
    outcome = await scanner.execute(now=MOMENT)
    assert outcome.skipped == "calendar_short"
    assert quotes.calls == []


async def test_skip_when_snapshot_is_stale() -> None:
    stale = MOMENT - timedelta(seconds=600)
    batch = _batch(_quote(as_of=stale))
    scanner = _scanner(quotes=FakeQuotes(batch))
    outcome = await scanner.execute(now=MOMENT)
    assert outcome.skipped == "stale_snapshot"
