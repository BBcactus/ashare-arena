"""个股分时读用例：当日走实时、历史走库、库空回退实时补取（全 fake，不连真库）。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.marketdata.application.get_minute import (
    FALLBACK_BAR_COUNT,
    TODAY_BAR_COUNT,
    GetMinuteBars,
)
from app.marketdata.domain.models import Kline, MinuteBar
from app.shared.infra.calendar import TradingCalendar
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.time import CN_TZ, now_cn, trade_date_of

TODAY = trade_date_of(now_cn())
HISTORY = TODAY - timedelta(days=3)


def _bar(day: date, hh: int, mm: int, close: str = "10.00", klt: int = 1) -> MinuteBar:
    return MinuteBar(
        bar_time=datetime.combine(day, time(hh, mm), tzinfo=CN_TZ),
        open=Decimal(close),
        high=Decimal(close),
        low=Decimal(close),
        close=Decimal(close),
        volume=100,
        amount=Decimal(1000),
        klt=klt,
    )


def _daily(day: date, close: str) -> Kline:
    return Kline(
        code="600000",
        trade_date=day,
        open=Decimal(close),
        high=Decimal(close),
        low=Decimal(close),
        close=Decimal(close),
        volume=1000,
        amount=Decimal(10000),
        as_of=datetime.combine(day, time(15, 0), tzinfo=CN_TZ),
        ingested_at=datetime.combine(day, time(15, 5), tzinfo=CN_TZ),
    )


class FakeMinutePort:
    """替身分钟线源：返回预置 bar，或抛 `DataUnavailable`。"""

    def __init__(self, bars: list[MinuteBar] | None = None, *, error: bool = False) -> None:
        self._bars = bars or []
        self._error = error
        self.calls: list[dict[str, Any]] = []

    async def get_minute_bars(self, code: str, *, klt: int = 5, count: int = 240):
        self.calls.append({"code": code, "klt": klt, "count": count})
        if self._error:
            raise DataUnavailable(f"{code} 无 {klt} 分钟 K 线")
        return list(self._bars)


class FakeKlinePort:
    """替身日线源：只用来取昨收。"""

    def __init__(self, bars: list[Kline] | None = None, *, error: bool = False) -> None:
        self._bars = bars or []
        self._error = error
        self.calls = 0

    async def get_kline_daily(self, code: str, count: int = 120, adjust: str = "qfq", *, period="1d"):
        self.calls += 1
        if self._error:
            raise DataUnavailable(f"本地库没有 {code} 的日线")
        return list(self._bars)


class FakeReadRepo:
    """替身只读仓储：`list_minute_bars` 返回预置行。"""

    def __init__(self, rows: list[dict] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, date]] = []

    async def list_minute_bars(self, code: str, trade_date: date) -> list[dict]:
        self.calls.append((code, trade_date))
        return list(self.rows)


class FakeCalendar:
    """替身交易日历端口：`get_calendar()` 返回预置日历。"""

    def __init__(self, days: list[date]) -> None:
        self._calendar = TradingCalendar.from_dates(days)

    async def get_calendar(self) -> TradingCalendar:
        return self._calendar


def _usecase(
    *, minute: FakeMinutePort, kline: FakeKlinePort | None = None, repo: FakeReadRepo | None = None
) -> GetMinuteBars:
    @asynccontextmanager
    async def _scope():
        yield repo or FakeReadRepo()

    return GetMinuteBars(
        minute,
        kline or FakeKlinePort([_daily(HISTORY - timedelta(days=1), "10.50")]),
        _scope,
        FakeCalendar([HISTORY - timedelta(days=1), HISTORY, TODAY]),
    )


async def test_today_uses_realtime_klt1() -> None:
    port = FakeMinutePort([_bar(TODAY, 9, 31), _bar(TODAY, 9, 32)])
    result = await _usecase(minute=port).execute("600000")

    assert port.calls == [{"code": "600000", "klt": 1, "count": TODAY_BAR_COUNT}]
    assert result.gap is None
    assert result.fact["klt"] == 1
    assert result.fact["source"] == "eastmoney"
    assert len(result.fact["bars"]) == 2


async def test_history_reads_db_without_touching_realtime() -> None:
    port = FakeMinutePort([_bar(TODAY, 9, 31)])
    repo = FakeReadRepo(
        [
            {
                "bar_time": datetime.combine(HISTORY, time(9, 35), tzinfo=CN_TZ),
                "klt": 5,
                "open": Decimal("10.1"),
                "high": Decimal("10.2"),
                "low": Decimal("10.0"),
                "close": Decimal("10.15"),
                "volume": 500,
                "amount": Decimal(5000),
                "source": "eastmoney",
            }
        ]
    )
    result = await _usecase(minute=port, repo=repo).execute("600000", trade_date=HISTORY)

    assert port.calls == []
    assert repo.calls == [("600000", HISTORY)]
    assert result.fact["source"] == "kline_minute"
    assert result.fact["klt"] == 5
    assert result.fact["trade_date"] == HISTORY.isoformat()


async def test_history_falls_back_to_realtime_and_says_so() -> None:
    port = FakeMinutePort([_bar(HISTORY, 14, 59, klt=1)])
    repo = FakeReadRepo([])
    result = await _usecase(minute=port, repo=repo).execute("600000", trade_date=HISTORY)

    assert port.calls == [{"code": "600000", "klt": 1, "count": FALLBACK_BAR_COUNT}]
    assert result.gap is None
    assert result.fact["source"] == "eastmoney"
    assert result.evidence is not None and result.evidence.startswith("实时补取")


async def test_both_sources_empty_returns_chinese_gap() -> None:
    result = await _usecase(minute=FakeMinutePort([]), repo=FakeReadRepo([])).execute(
        "600000", trade_date=HISTORY
    )

    assert result.fact is None
    assert result.gap is not None and "无分时数据" in result.gap


async def test_prev_close_is_none_when_daily_missing() -> None:
    port = FakeMinutePort([_bar(TODAY, 9, 31)])
    result = await _usecase(minute=port, kline=FakeKlinePort(error=True)).execute("600000")

    assert result.fact["prev_close"] is None


async def test_prev_close_uses_last_bar_before_target() -> None:
    yesterday = HISTORY - timedelta(days=1)
    kline = FakeKlinePort([_daily(yesterday, "10.50"), _daily(HISTORY, "11.00"), _daily(TODAY, "12.00")])
    port = FakeMinutePort([_bar(TODAY, 9, 31)])
    result = await _usecase(minute=port, kline=kline).execute("600000")

    assert result.fact["prev_close"] == "11.00"


@pytest.mark.parametrize("code", ["", "   ", "60000X", "6000001"])
async def test_invalid_code_raises(code: str) -> None:
    with pytest.raises(InvalidArgument):
        await _usecase(minute=FakeMinutePort([])).execute(code)


async def test_bars_sorted_by_bar_time() -> None:
    port = FakeMinutePort([_bar(TODAY, 9, 33), _bar(TODAY, 9, 31), _bar(TODAY, 9, 32)])
    result = await _usecase(minute=port).execute("600000")

    times = [bar["bar_time"] for bar in result.fact["bars"]]
    assert times == sorted(times)
    assert times[0].endswith("09:31:00+08:00")


async def test_future_trade_date_rejected() -> None:
    with pytest.raises(InvalidArgument):
        await _usecase(minute=FakeMinutePort([])).execute(
            "600000", trade_date=TODAY + timedelta(days=1)
        )
