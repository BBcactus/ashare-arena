"""交易日硬约束（`docs/time-semantics.md` §3）。

覆盖三件事：
1. 离线休市表 `is_trading_day` 的纯函数语义（周末 / 节假日 / 工作日）；
2. `TradingCalendar` 对「今天」不再靠日线（今天的日线要收盘后才有）；
3. 三个消费方（pulse / watch / quote-snapshot）在周末 09:33 早退，
   以及日历适配器缓存必须跨过 09:30 失效。
"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

from app.agent.application.watch_evaluator import EvaluateWatches
from app.marketdata.application.collect_snapshot import CollectQuoteSnapshot
from app.marketdata.domain.trading_days import HOLIDAYS, is_trading_day
from app.marketdata.infrastructure.eastmoney import EastmoneyCalendarAdapter
from app.marketdata.infrastructure.legacy_failover import LegacyKlineFailover
from app.shared.infra.cache import TTLCache
from app.shared.infra.calendar import TradingCalendar
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ
from app.system.application.pulse import PulseEngine

SUNDAY_MORNING = datetime(2026, 11, 22, 9, 33, tzinfo=CN_TZ)  # 2026-11-22 周日


# ---------- 1. 离线休市表 ----------


def test_weekend_is_not_trading_day():
    assert is_trading_day(date(2026, 11, 21)) is False  # 周六
    assert is_trading_day(date(2026, 11, 22)) is False  # 周日


def test_holiday_table_covers_three_years():
    years = {day.year for day in HOLIDAYS}
    assert {2025, 2026, 2027} <= years
    # 只列工作日休市的日子：周末不该出现在表里
    assert all(day.weekday() < 5 for day in HOLIDAYS)


def test_2026_holidays_are_not_trading_days():
    days_2026 = sorted(day for day in HOLIDAYS if day.year == 2026)
    assert len(days_2026) >= 15
    for day in days_2026[:3]:
        assert is_trading_day(day) is False
    # 元旦 / 春节 / 国庆 的具体日期（2026 年国务院放假安排）
    assert is_trading_day(date(2026, 1, 1)) is False
    assert is_trading_day(date(2026, 2, 17)) is False
    assert is_trading_day(date(2026, 10, 1)) is False


def test_normal_weekday_is_trading_day():
    assert is_trading_day(date(2026, 11, 23)) is True  # 周一
    assert is_trading_day(date(2026, 11, 20)) is True  # 周五


# ---------- 2. TradingCalendar：今天不靠日线 ----------


def test_calendar_today_uses_holiday_table_not_kline():
    """核心回归：日历只到昨天时，「今天」仍必须是交易日。

    旧实现纯 bisect，今天的日线收盘后才有 → 开盘前判「今天不是交易日」。
    """
    calendar = TradingCalendar.from_dates(
        (date(2026, 11, 19), date(2026, 11, 20))
    )
    today = date(2026, 11, 23)
    assert calendar.is_trading_day(today, today=today) is True
    # 未来同理：周末与节假日不是交易日
    assert calendar.is_trading_day(date(2026, 11, 28), today=today) is False
    assert calendar.is_trading_day(date(2027, 1, 1), today=today) is False
    # 历史仍以日线为准（日历里没有的周一就是没有数据）
    assert calendar.is_trading_day(date(2026, 11, 16), today=today) is False


def test_calendar_history_still_uses_kline():
    calendar = TradingCalendar.from_dates((date(2026, 11, 19), date(2026, 11, 20)))
    today = date(2026, 11, 23)
    assert calendar.is_trading_day(date(2026, 11, 20), today=today) is True
    assert calendar.is_trading_day(date(2026, 11, 21), today=today) is False


# ---------- 3. 三个消费方在周日早退 ----------


async def test_pulse_skips_on_sunday():
    engine = PulseEngine(market=SimpleNamespace(), trading=SimpleNamespace())
    result = await engine.execute(now=SUNDAY_MORNING)
    assert result.ran is False
    assert "非交易日" in result.skipped


async def test_watch_evaluator_skips_on_sunday():
    evaluator = EvaluateWatches(
        repo=SimpleNamespace(), quotes=SimpleNamespace(), events=SimpleNamespace()
    )
    result = await evaluator.execute(now=SUNDAY_MORNING)
    assert result.ran is False
    assert "非交易日" in result.skipped


async def test_collect_snapshot_skips_on_sunday():
    use_case = CollectQuoteSnapshot(quotes=SimpleNamespace(), repository=SimpleNamespace())
    result = await use_case.execute(now=SUNDAY_MORNING)
    assert result.ran is False
    assert result.skipped == "non_trading_day"


# ---------- 4. 日历缓存不能跨过 09:30 ----------


class FakeKlinePort:
    def __init__(self, days: list[date]) -> None:
        self.days = days
        self.calls = 0

    async def get_index_kline(self, symbol: str, **kwargs: object) -> list[SimpleNamespace]:
        self.calls += 1
        return [SimpleNamespace(trade_date=day) for day in self.days]


def _adapter(
    state: dict[str, datetime], days: list[date]
) -> tuple[EastmoneyCalendarAdapter, FakeKlinePort]:
    kline = FakeKlinePort(days)
    cache = TTLCache(clock=lambda: state["now"].timestamp())
    adapter = EastmoneyCalendarAdapter(
        kline, cache=cache, clock=lambda: state["now"]
    )
    return adapter, kline


class FailingKlinePort:
    """模拟主源指数日线被封：任何调用都抛 `DataUnavailable`。"""

    async def get_index_kline(
        self, symbol: str, **kwargs: object
    ) -> list[SimpleNamespace]:
        raise DataUnavailable("主源指数日线不可用")


async def test_calendar_survives_primary_index_kline_outage():
    """P5.2：东财指数日线挂掉时，日历走回退链仍能构建交易日集合。"""
    days = [date(2026, 11, 19), date(2026, 11, 20)]
    failover = LegacyKlineFailover(FailingKlinePort(), FakeKlinePort(days))
    adapter = EastmoneyCalendarAdapter(failover, cache=TTLCache())

    calendar = await adapter.get_calendar()

    assert calendar.days == tuple(days)
    assert calendar.is_trading_day(date(2026, 11, 20), today=date(2026, 11, 23))
    assert not calendar.is_trading_day(date(2026, 11, 21), today=date(2026, 11, 23))


async def test_calendar_cache_expires_across_open():
    """开盘前拿到的日历，09:30 之后必须重取（旧实现 TTL 1 小时会跨过开盘）。"""
    state = {"now": datetime(2026, 11, 23, 8, 0, tzinfo=CN_TZ)}
    adapter, kline = _adapter(state, [date(2026, 11, 19), date(2026, 11, 20)])

    await adapter.get_calendar()
    assert kline.calls == 1

    state["now"] = datetime(2026, 11, 23, 9, 29, tzinfo=CN_TZ)
    await adapter.get_calendar()
    assert kline.calls == 1  # 09:30 前仍命中开盘前那份

    state["now"] = datetime(2026, 11, 23, 9, 31, tzinfo=CN_TZ)
    await adapter.get_calendar()
    assert kline.calls == 2  # 跨过 09:30 必须失效


async def test_calendar_cache_after_close_lasts_until_next_open():
    state = {"now": datetime(2026, 11, 23, 15, 30, tzinfo=CN_TZ)}
    adapter, kline = _adapter(state, [date(2026, 11, 20)])

    await adapter.get_calendar()
    assert kline.calls == 1

    state["now"] = datetime(2026, 11, 24, 9, 29, tzinfo=CN_TZ)
    await adapter.get_calendar()
    assert kline.calls == 1  # 收盘后缓存到次日 09:30

    state["now"] = datetime(2026, 11, 24, 9, 31, tzinfo=CN_TZ)
    await adapter.get_calendar()
    assert kline.calls == 2
