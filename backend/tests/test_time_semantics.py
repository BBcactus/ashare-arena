"""时间语义单测：时段边界 + 采集对齐 as_of（docs/time-semantics.md）。"""
from __future__ import annotations

from datetime import date, datetime, time

import pytest

from app.shared.kernel.time import (
    CN_TZ,
    MARKET_CLOSE,
    ZT_POOL_READY,
    MarketPhase,
    combine_cn,
    market_phase,
    snapshot_as_of,
)


def at(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 11, 18, hour, minute, second, tzinfo=CN_TZ)


@pytest.mark.parametrize(
    ("moment", "phase"),
    [
        (at(8, 0), MarketPhase.PRE_MARKET),
        (at(9, 15), MarketPhase.CALL_AUCTION_OPEN),
        (at(9, 20), MarketPhase.CALL_AUCTION_LOCKED),
        (at(9, 25), MarketPhase.AUCTION_SETTLED),
        (at(9, 30), MarketPhase.MORNING),
        (at(11, 30), MarketPhase.LUNCH_BREAK),
        (at(13, 0), MarketPhase.AFTERNOON),
        (at(14, 57), MarketPhase.CLOSING_AUCTION),
        (at(15, 0), MarketPhase.CLOSED),
    ],
)
def test_market_phase_boundaries(moment: datetime, phase: MarketPhase):
    assert market_phase(moment) is phase


def test_snapshot_as_of_historical_is_ready_time():
    assert snapshot_as_of(date(2026, 11, 18), ZT_POOL_READY) == combine_cn(
        date(2026, 11, 18), ZT_POOL_READY
    )


def test_snapshot_as_of_today_before_ready_is_now():
    now = datetime(2026, 11, 18, 14, 0, tzinfo=CN_TZ)
    assert snapshot_as_of(date(2026, 11, 18), ZT_POOL_READY, now=now) == now


def test_snapshot_as_of_today_after_ready_is_ready_time():
    now = datetime(2026, 11, 18, 15, 30, tzinfo=CN_TZ)
    assert snapshot_as_of(date(2026, 11, 18), ZT_POOL_READY, now=now) == combine_cn(
        date(2026, 11, 18), ZT_POOL_READY
    )


def test_snapshot_as_of_future_raises():
    with pytest.raises(ValueError):
        snapshot_as_of(date(2026, 11, 19), ZT_POOL_READY, now=at(15, 30))


def test_combine_cn_uses_shanghai_offset():
    moment = combine_cn(date(2026, 11, 18), MARKET_CLOSE)
    assert moment.utcoffset().total_seconds() == 8 * 3600
    assert moment.time() == time(15, 0)
