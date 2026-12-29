"""交易日历查询（`GET /api/v1/market/calendar`）：单日 / 区间 / 预估年份口径。

纯函数 `day_flags` 已有覆盖（tests/test_calendar_view.py），这里守的是 agent 侧用例：
- 单日查询把结论提到顶层，区间查询给逐日 days[] + 前后交易日；
- `trade_date` 与 `start`/`end` 互斥、区间反向、超过 62 天都是 422 领域的 InvalidArgument；
- 预估年份（2027+）的「是否开市」只是估算 → gap 显式，不静默当权威。
"""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from app.marketdata.application.trading_calendar import (
    GAP_TRADING_CALENDAR_ESTIMATED,
    MAX_CALENDAR_DAYS,
    GetTradingCalendar,
)
from app.shared.kernel.errors import InvalidArgument

BEIJING = ZoneInfo("Asia/Shanghai")
module_loop = pytest.mark.asyncio(loop_scope="session")


def _usecase(day: date = date(2026, 12, 7)) -> GetTradingCalendar:
    return GetTradingCalendar(clock=lambda: datetime(day.year, day.month, day.day, 9, 0, tzinfo=BEIJING))


async def test_single_day_holiday_is_not_trading_day() -> None:
    result = await _usecase().execute(trade_date=date(2026, 10, 1))
    fact = result.to_dict()["fact"]
    assert fact["date"] == "2026-10-01"
    assert fact["is_trading_day"] is False
    assert fact["estimated"] is False
    assert fact["holiday"] == "国庆"
    assert fact["days"] == [
        {
            "date": "2026-10-01",
            "weekday": 4,
            "weekday_label": "周四",
            "is_trading_day": False,
            "estimated": False,
            "holiday": "国庆",
        }
    ]
    # 前后交易日跨过整段假期：节前 09-30，节后 10-09。
    assert fact["previous_trading_day"] == "2026-09-30"
    assert fact["next_trading_day"] == "2026-10-09"
    assert result.to_dict()["gap"] is None


async def test_default_is_today() -> None:
    result = await _usecase().execute()
    fact = result.to_dict()["fact"]
    assert fact["today"] == "2026-12-07"
    assert fact["date"] == "2026-12-07"
    assert fact["is_trading_day"] is True
    assert fact["start"] == fact["end"] == "2026-12-07"


async def test_range_counts_trading_days_and_keeps_holiday_names() -> None:
    result = await _usecase().execute(start=date(2026, 9, 30), end=date(2026, 10, 9))
    fact = result.to_dict()["fact"]
    assert fact["span_days"] == 10
    # 09-30、10-09 两个交易日，中间国庆 + 周末。
    assert fact["trading_day_count"] == 2
    assert [item["date"] for item in fact["days"] if item["is_trading_day"]] == [
        "2026-09-30",
        "2026-10-09",
    ]
    assert fact["previous_trading_day"] == "2026-09-29"
    assert fact["next_trading_day"] == "2026-10-12"
    assert result.to_dict()["gap"] is None


async def test_estimated_year_returns_gap_not_silent_truth() -> None:
    result = await _usecase().execute(trade_date=date(2027, 1, 4))
    payload = result.to_dict()
    assert payload["fact"]["estimated"] is True
    assert GAP_TRADING_CALENDAR_ESTIMATED in payload["gap"]
    assert "2027-01-04" in payload["gap"]


async def test_estimated_gap_in_range_names_first_days() -> None:
    result = await _usecase().execute(start=date(2027, 1, 1), end=date(2027, 1, 5))
    gap = result.to_dict()["gap"]
    assert GAP_TRADING_CALENDAR_ESTIMATED in gap
    assert "等" in gap  # 超过 3 个预估日时用「等」收尾


async def test_rejects_trade_date_with_range() -> None:
    with pytest.raises(InvalidArgument, match="不能同时传"):
        await _usecase().execute(trade_date=date(2026, 12, 7), start=date(2026, 12, 7))


async def test_rejects_reversed_range() -> None:
    with pytest.raises(InvalidArgument, match="不能早于"):
        await _usecase().execute(start=date(2026, 12, 11), end=date(2026, 12, 7))


async def test_rejects_range_over_budget() -> None:
    with pytest.raises(InvalidArgument, match=f"最多 {MAX_CALENDAR_DAYS} 天"):
        await _usecase().execute(start=date(2026, 1, 1), end=date(2026, 4, 1))
