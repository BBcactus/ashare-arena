"""交易日历单测：从指数日线倒推、不硬编码节假日、NoTradingDayError 边界。"""
from __future__ import annotations

from datetime import date

import pytest

from app.shared.infra.calendar import NoTradingDayError, TradingCalendar

DAYS = [
    date(2026, 11, 16),  # 周一
    date(2026, 11, 17),
    date(2026, 11, 18),
    date(2026, 11, 19),
    date(2026, 11, 20),  # 周五
    date(2026, 11, 23),  # 下周一（跳过周末）
]


@pytest.fixture()
def calendar() -> TradingCalendar:
    return TradingCalendar.from_dates(DAYS)


def test_dedupes_and_sorts():
    cal = TradingCalendar.from_dates(reversed(DAYS + DAYS))
    assert cal.days == tuple(DAYS)
    assert cal.first == DAYS[0]
    assert cal.last == DAYS[-1]


def test_is_trading_day(calendar: TradingCalendar):
    assert calendar.is_trading_day(date(2026, 11, 18))
    assert not calendar.is_trading_day(date(2026, 11, 21))  # 周六
    assert not calendar.is_trading_day(date(2026, 11, 22))  # 周日


def test_prev_trading_day_from_weekend(calendar: TradingCalendar):
    assert calendar.prev_trading_day(date(2026, 11, 21)) == date(2026, 11, 20)
    assert calendar.prev_trading_day(date(2026, 11, 23)) == date(2026, 11, 20)


def test_prev_trading_day_before_start_raises(calendar: TradingCalendar):
    with pytest.raises(NoTradingDayError):
        calendar.prev_trading_day(DAYS[0])


def test_next_trading_day(calendar: TradingCalendar):
    assert calendar.next_trading_day(date(2026, 11, 20)) == date(2026, 11, 23)


def test_latest_on_or_before(calendar: TradingCalendar):
    assert calendar.latest_on_or_before(date(2026, 11, 22)) == date(2026, 11, 20)


def test_shift(calendar: TradingCalendar):
    assert calendar.shift(date(2026, 11, 18), 2) == date(2026, 11, 20)
    assert calendar.shift(date(2026, 11, 18), -1) == date(2026, 11, 17)


def test_count_between(calendar: TradingCalendar):
    assert calendar.count_between(date(2026, 11, 16), date(2026, 11, 20)) == 5
    assert calendar.trading_days_between(date(2026, 11, 20), date(2026, 11, 23)) == [
        date(2026, 11, 20),
        date(2026, 11, 23),
    ]


def test_empty_calendar_raises():
    empty = TradingCalendar.from_dates([])
    with pytest.raises(NoTradingDayError):
        _ = empty.first
    with pytest.raises(NoTradingDayError):
        empty.is_trading_day(date(2026, 11, 18))
