from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal

import pytest

from app.marketdata.application.get_quote import GetIndexKline, GetKline
from app.marketdata.domain.models import Kline
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ

TODAY = date(2026, 12, 3)
NOW = datetime(2026, 12, 3, 10, 30, tzinfo=CN_TZ)


def bar(day, close="9.85"):
    return Kline(
        code="600601",
        trade_date=day,
        open=Decimal(10),
        high=Decimal("10.6"),
        low=Decimal("9.8"),
        close=Decimal(close),
        volume=1000,
        amount=Decimal(10000),
        as_of=datetime.combine(day, datetime.min.time(), tzinfo=CN_TZ).replace(hour=15),
        ingested_at=NOW,
        source="test",
    )


class History:
    def __init__(self, bars):
        self.bars = bars

    async def get_kline_daily_all(self, code, *, adjust):
        assert code == "600601" and adjust == "qfq"
        return self.bars

    async def get_index_kline_all(self, code, *, adjust):
        return self.bars


class Recent:
    def __init__(self, bars):
        self.bars, self.calls = bars, 0

    async def get_kline_daily(self, code, count, adjust, *, period):
        assert code == "600601" and count == 2 and adjust == "qfq" and period == "1d"
        self.calls += 1
        if isinstance(self.bars, Exception):
            raise self.bars
        return self.bars

    async def get_index_kline(self, code, count, adjust, *, period):
        self.calls += 1
        return self.bars


async def test_stock_and_index_share_current_candle_merging_and_finality():
    previous = bar(date(2026, 12, 2))
    current = bar(TODAY, "10.14")
    history = History([previous])
    stock = await GetKline(Recent([previous, current]), history_port=history).execute(
        "600601", full_history=True, now=NOW
    )
    index = await GetIndexKline(Recent([previous, current]), history_port=history).execute(
        "sh", full_history=True, now=NOW
    )
    assert stock.fact["bars"] == index.fact["bars"]
    assert stock.fact["count"] == 2 and stock.gap is None
    latest = stock.fact["bars"][-1]
    assert latest["trade_date"] == "2026-12-03" and latest["close"] == "10.14"
    assert latest["is_final"] is False and stock.as_of == NOW
    assert len(history.bars) == 1


async def test_stock_replaces_today_without_repeating_candle():
    previous = bar(date(2026, 12, 2))
    result = await GetKline(
        Recent([previous, bar(TODAY, "10.14")]),
        history_port=History([previous, bar(TODAY, "10.0")]),
    ).execute("600601", full_history=True, now=NOW)
    assert result.fact["count"] == 2
    assert result.fact["bars"][-1]["close"] == "10.14"


@pytest.mark.parametrize(
    "recent",
    [
        [],
        DataUnavailable("上游不可用"),
        [bar(date(2026, 12, 2))],
        [bar(date(2026, 12, 2)), replace(bar(TODAY), high=Decimal(0))],
    ],
)
async def test_stock_live_missing_keeps_history_and_exposes_gap(recent):
    result = await GetKline(Recent(recent), history_port=History([bar(date(2026, 12, 2))])).execute(
        "600601", full_history=True, now=NOW
    )
    assert result.fact["count"] == 1 and "当天日线暂不可用" in result.gap


async def test_qfq_mismatched_anchor_is_not_silently_joined():
    previous = bar(date(2026, 12, 2))
    changed_anchor = replace(previous, close=Decimal("9.50"))
    result = await GetKline(
        Recent([changed_anchor, bar(TODAY)]), history_port=History([previous])
    ).execute("600601", full_history=True, now=NOW)
    assert "复权基准不一致" in result.gap
    assert result.fact["count"] == 1 and result.fact["bars"][0]["close"] == "9.85"


@pytest.mark.parametrize(
    "moment",
    [
        datetime(2026, 12, 3, 8, tzinfo=CN_TZ),
        datetime(2026, 12, 3, 16, tzinfo=CN_TZ),
        datetime(2026, 12, 5, 10, tzinfo=CN_TZ),
    ],
)
async def test_stock_history_does_not_fetch_live_before_open_after_close_or_weekend(moment):
    port = Recent([])
    result = await GetKline(port, history_port=History([bar(date(2026, 12, 2))])).execute(
        "600601", full_history=True, now=moment
    )
    assert result.gap is None and port.calls == 0
