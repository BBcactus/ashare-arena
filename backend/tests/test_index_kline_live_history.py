from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal

import pytest

from app.marketdata.application.get_quote import GetIndexKline
from app.marketdata.domain.models import Kline
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ


def bar(day, close="3667.76", hour=15):
    moment = datetime.combine(day, datetime.min.time(), tzinfo=CN_TZ).replace(hour=hour)
    return Kline(
        code="sh",
        trade_date=day,
        open=Decimal(3650),
        high=Decimal(3700),
        low=Decimal(3600),
        close=Decimal(close),
        volume=1200,
        amount=Decimal(4500000),
        as_of=moment,
        ingested_at=moment,
        source="test",
    )


class History:
    def __init__(self, bars):
        self.bars = bars

    async def get_index_kline_all(self, *args, **kwargs):
        return self.bars


class Recent:
    def __init__(self, bars):
        self.bars, self.calls = bars, 0

    async def get_index_kline(self, key, *, count, adjust, period):
        assert key == "sh" and count == 2 and period == "1d"
        self.calls += 1
        if isinstance(self.bars, Exception):
            raise self.bars
        return self.bars


async def test_full_history_adds_today_and_keeps_database_history_unchanged():
    yesterday, today = date(2026, 12, 2), date(2026, 12, 3)
    old = [bar(yesterday)]
    recent = Recent([bar(yesterday, "3600"), bar(today, "3668.85", 9)])
    result = await GetIndexKline(recent, history_port=History(old)).execute(
        "sh", full_history=True, now=datetime(2026, 12, 3, 9, 40, tzinfo=CN_TZ)
    )
    assert result.fact["count"] == 2 and result.gap is None
    previous, current = result.fact["bars"]
    assert previous["close"] == "3667.76" and previous["is_final"] is True
    assert current["trade_date"] == "2026-12-03" and current["close"] == "3668.85"
    assert current["is_final"] is False and current["volume"] == 1200
    assert len(old) == 1


async def test_current_day_replaced_without_duplicate_or_future_timestamp():
    today = date(2026, 12, 3)
    old = bar(today, "3650", 9)
    live = replace(bar(today, "3668", 15), ingested_at=datetime(2026, 12, 3, 9, 40, tzinfo=CN_TZ))
    result = await GetIndexKline(Recent([live]), history_port=History([old])).execute(
        "sh", full_history=True, now=datetime(2026, 12, 3, 9, 41, tzinfo=CN_TZ)
    )
    assert result.fact["count"] == 1
    assert result.fact["bars"][0]["close"] == "3668"
    assert result.as_of == live.ingested_at


@pytest.mark.parametrize(
    "recent",
    [
        [],
        [bar(date(2026, 12, 2))],
        DataUnavailable("行情源不可用"),
        [replace(bar(date(2026, 12, 3)), high=Decimal(0))],
    ],
)
async def test_missing_or_invalid_today_retains_history_and_reports_gap(recent):
    result = await GetIndexKline(
        Recent(recent), history_port=History([bar(date(2026, 12, 2))])
    ).execute("sh", full_history=True, now=datetime(2026, 12, 3, 10, tzinfo=CN_TZ))
    assert result.fact["count"] == 1 and result.fact["bars"][0]["trade_date"] == "2026-12-02"
    assert "当天日线暂不可用" in result.gap


@pytest.mark.parametrize(
    "moment",
    [
        datetime(2026, 12, 3, 8, tzinfo=CN_TZ),
        datetime(2026, 12, 3, 16, tzinfo=CN_TZ),
        datetime(2026, 12, 5, 10, tzinfo=CN_TZ),
    ],
)
async def test_preopen_closed_and_weekend_do_not_fetch_live_history(moment):
    recent = Recent(AssertionError("不应回源"))
    await GetIndexKline(recent, history_port=History([bar(date(2026, 12, 2))])).execute(
        "sh", full_history=True, now=moment
    )
    assert recent.calls == 0
