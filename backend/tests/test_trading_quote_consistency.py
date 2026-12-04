"""竞价时段 quote / 五档时间一致性：两次独立取数拼出来的行情不可用于成交。

2026-12-04 09:26 事故里，600459 的价格与 600601 的盘口被拼在了一起。同批请求做不到时，
用「两边时间戳对不上就不触发/不撮合」兜底；这里锁住这条兜底的口径。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.trading.domain.models import BookLevel, BookView
from app.trading.domain.quote_consistency import auction_quote_book_skew_gap

CN = ZoneInfo("Asia/Shanghai")
DAY = date(2026, 12, 4)


def _at(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 12, 4, hour, minute, second, tzinfo=CN)


def _book(ts: datetime | None) -> BookView:
    return BookView(
        code="600459",
        bids=(BookLevel(price=Decimal("15.50"), qty=100),),
        asks=(BookLevel(price=Decimal("15.60"), qty=100),),
        ts=ts,
        ingested_at=ts or _at(9, 26),
        trade_date=DAY,
        source="test",
    )


def test_matching_timestamps_pass_in_auction():
    assert (
        auction_quote_book_skew_gap(
            quote_as_of=_at(9, 26, 0),
            book=_book(_at(9, 26, 1)),
            now=_at(9, 26, 2),
            max_skew_seconds=2.0,
        )
        is None
    )


def test_skew_beyond_threshold_rejects_in_auction():
    reason = auction_quote_book_skew_gap(
        quote_as_of=_at(9, 26, 0),
        book=_book(_at(9, 26, 5)),
        now=_at(9, 26, 6),
        max_skew_seconds=2.0,
    )
    assert reason == "quote.book_skew"


def test_missing_quote_timestamp_is_no_data():
    assert (
        auction_quote_book_skew_gap(
            quote_as_of=None,
            book=_book(_at(9, 26)),
            now=_at(9, 26, 1),
            max_skew_seconds=2.0,
        )
        == "quote.missing"
    )


def test_missing_book_timestamp_is_no_data():
    assert (
        auction_quote_book_skew_gap(
            quote_as_of=_at(9, 26),
            book=_book(None),
            now=_at(9, 26, 1),
            max_skew_seconds=2.0,
        )
        == "book.no_timestamp"
    )


def test_continuous_session_does_not_apply_skew_gate():
    """连续竞价由五档自身的 10s 鲜度闸把关，不再叠加两条时间戳的差。"""
    assert (
        auction_quote_book_skew_gap(
            quote_as_of=_at(10, 0, 0),
            book=_book(_at(10, 0, 30)),
            now=_at(10, 0, 31),
            max_skew_seconds=2.0,
        )
        is None
    )


def test_auction_window_covers_0915_to_0930():
    from app.shared.kernel.time import is_opening_auction_window

    assert is_opening_auction_window(_at(9, 15)) is True
    assert is_opening_auction_window(_at(9, 25)) is True  # AUCTION_SETTLED
    assert is_opening_auction_window(_at(9, 29)) is True
    assert is_opening_auction_window(_at(9, 30)) is False
    assert is_opening_auction_window(_at(10, 0)) is False
