"""价格区间纯函数单测：涨跌停 ∩ 笼子 / 缺字段 gap / 与旧 check_price 等价。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

import pytest

from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Board, Side, board_of, round_price
from app.trading.domain import matching
from app.trading.domain.models import BookLevel, BookView, QuoteView
from app.trading.domain.price_band import PriceBand, check_price, effective_band

NOW = datetime(2026, 12, 2, 10, 31, 0, tzinfo=CN_TZ)
TODAY = date(2026, 12, 2)
MAIN = "600000"
GEM = "300750"
STAR = "688981"


def _book(*, asks=(), bids=()) -> BookView:
    return BookView(
        code=MAIN,
        bids=tuple(BookLevel(price=Decimal(p), qty=q) for p, q in bids),
        asks=tuple(BookLevel(price=Decimal(p), qty=q) for p, q in asks),
        ts=NOW,
        ingested_at=NOW,
        trade_date=TODAY,
        source="test",
    )


def _quote(
    *,
    price: str | None = "10.00",
    prev_close: str | None = "10.00",
    limit_up: str | None = "11.00",
    limit_down: str | None = "9.00",
    as_of: datetime | None = NOW,
) -> QuoteView:
    # prev_close/price 为 None 时用 0 占位，避免构造非法 QuoteView；语义等价（<=0 视为缺失）。
    return QuoteView(
        code=MAIN,
        name="测试",
        price=Decimal(price or "0"),
        prev_close=Decimal(prev_close or "0"),
        limit_up=Decimal(limit_up) if limit_up is not None else None,
        limit_down=Decimal(limit_down) if limit_down is not None else None,
        as_of=as_of,  # type: ignore[arg-type]
        ingested_at=NOW,
        trade_date=TODAY,
    )


@dataclass(frozen=True)
class _PartialQuote:
    """模拟行情缺字段：直接给 None，验证 gaps 口径。"""

    price: Decimal | None
    prev_close: Decimal | None
    limit_up: Decimal | None
    limit_down: Decimal | None
    as_of: datetime | None


def _legacy_check_price(
    code: str,
    *,
    side: Side,
    price: Decimal,
    limit_up: Decimal | None,
    limit_down: Decimal | None,
    book: BookView,
    last_price: Decimal | None = None,
    prev_close: Decimal | None = None,
) -> list[str]:
    """重构前 `matching.check_price` 的逐字复刻（独立参考实现，不调用 price_band）。"""
    gaps: list[str] = []
    if (
        limit_up is not None
        and limit_down is not None
        and (price < limit_down or price > limit_up)
    ):
        gaps.append("risk.price_out_of_cage")
    if board_of(code) in (Board.GEM, Board.STAR):
        base = book.ask1 or book.bid1 if side is Side.BUY else book.bid1 or book.ask1
        base = base or last_price or prev_close
        if base and base > 0:
            if side is Side.BUY:
                cage_hi = round_price(base * Decimal("1.02"))
                if price > cage_hi:
                    gaps.append("risk.price_out_of_cage")
            else:
                cage_lo = round_price(base * Decimal("0.98"))
                if price < cage_lo:
                    gaps.append("risk.price_out_of_cage")
    return gaps


def test_main_board_band_is_limit_only():
    band = effective_band(MAIN, Side.BUY, _quote(), _book())

    assert band.limit_up == Decimal("11.00")
    assert band.limit_down == Decimal("9.00")
    assert band.cage_lo is None and band.cage_hi is None
    assert band.effective_lo == Decimal("9.00")
    assert band.effective_hi == Decimal("11.00")
    assert band.basis == "limit"
    assert band.as_of == NOW
    assert band.gaps == ()


@pytest.mark.parametrize("price", ["9.00", "10.00", "11.00"])
def test_limit_boundaries_are_inclusive(price):
    assert check_price(MAIN, Side.BUY, Decimal(price), _quote(), _book()) == []


@pytest.mark.parametrize("price", ["8.99", "11.01"])
def test_limit_boundaries_reject_outside(price):
    assert check_price(MAIN, Side.BUY, Decimal(price), _quote(), _book()) == [
        "risk.price_out_of_cage"
    ]


def test_gem_sell_cage_uses_bid1_and_intersects_limit():
    book = _book(asks=[("9.01", 100)], bids=[("9.00", 100)])
    band = effective_band(GEM, Side.SELL, _quote(limit_up="12.00", limit_down="8.00"), book)

    assert band.cage_lo == Decimal("8.82")
    assert band.cage_hi is None
    assert band.effective_lo == Decimal("8.82")
    assert band.effective_hi == Decimal("12.00")
    assert band.basis == "bid1=9.00×0.98"
    assert check_price(GEM, Side.SELL, Decimal("8.82"), _quote(limit_up="12.00", limit_down="8.00"), book) == []
    assert check_price(GEM, Side.SELL, Decimal("8.81"), _quote(limit_up="12.00", limit_down="8.00"), book) == [
        "risk.price_out_of_cage"
    ]


def test_star_buy_cage_uses_ask1_and_intersects_limit():
    book = _book(asks=[("11.00", 100)], bids=[("10.99", 100)])
    quote = _quote(limit_up="12.00", limit_down="8.00")
    band = effective_band(STAR, Side.BUY, quote, book)

    assert band.cage_hi == Decimal("11.22")
    assert band.cage_lo is None
    assert band.effective_lo == Decimal("8.00")
    assert band.effective_hi == Decimal("11.22")
    assert band.basis == "ask1=11.00×1.02"
    assert check_price(STAR, Side.BUY, Decimal("11.22"), quote, book) == []
    assert check_price(STAR, Side.BUY, Decimal("11.23"), quote, book) == ["risk.price_out_of_cage"]


def test_intersection_takes_stricter_limit_down():
    # 已跌停：笼子下沿 7.84 比跌停价 8.00 松，有效下沿必须取 8.00。
    book = _book(asks=[("8.01", 100)], bids=[("8.00", 100)])
    quote = _quote(limit_up="12.00", limit_down="8.00")
    band = effective_band(GEM, Side.SELL, quote, book)

    assert band.cage_lo == Decimal("7.84")
    assert band.effective_lo == Decimal("8.00")
    # 7.99 只越涨跌停；7.83 同时越涨跌停和笼子 → 历史口径返回两条同码。
    assert check_price(GEM, Side.SELL, Decimal("7.99"), quote, book) == ["risk.price_out_of_cage"]
    assert check_price(GEM, Side.SELL, Decimal("7.83"), quote, book) == [
        "risk.price_out_of_cage",
        "risk.price_out_of_cage",
    ]


def test_side_symmetry():
    book = _book(asks=[("10.00", 100)], bids=[("9.99", 100)])
    quote = _quote(limit_up="12.00", limit_down="8.00")
    buy = effective_band(GEM, Side.BUY, quote, book)
    sell = effective_band(GEM, Side.SELL, quote, book)

    assert (buy.cage_hi, buy.cage_lo) == (Decimal("10.20"), None)
    assert (sell.cage_hi, sell.cage_lo) == (None, Decimal("9.79"))
    assert buy.basis == "ask1=10.00×1.02"
    assert sell.basis == "bid1=9.99×0.98"


def test_side_falls_back_to_opposite_book_side():
    # 买方向没有卖档时退到买一（旧 price_cage 的 or 链）。
    book = _book(bids=[("9.50", 100)])
    band = effective_band(GEM, Side.BUY, _quote(), book)
    assert band.cage_hi == Decimal("9.69")
    assert band.basis == "bid1=9.50×1.02"


def test_cage_base_falls_back_to_last_then_prev_close():
    quote = _quote(price="10.00", prev_close="9.50", limit_up="12.00", limit_down="8.00")
    last_band = effective_band(GEM, Side.BUY, quote, _book())
    assert last_band.cage_hi == Decimal("10.20")
    assert last_band.basis == "last=10.00×1.02"

    prev_band = effective_band(GEM, Side.BUY, _quote(price=None, prev_close="9.50"), _book())
    assert prev_band.cage_hi == Decimal("9.69")
    assert prev_band.basis == "prev_close=9.50×1.02"


def test_missing_prev_close_is_a_gap_not_zero():
    quote = _PartialQuote(
        price=Decimal("10.00"),
        prev_close=None,
        limit_up=None,
        limit_down=None,
        as_of=None,
    )
    band = effective_band(GEM, Side.BUY, quote, _book())

    assert "quote.no_prev_close" in band.gaps
    assert band.limit_up is None and band.limit_down is None
    assert band.cage_hi == Decimal("10.20")
    assert band.effective_hi == Decimal("10.20")
    assert band.as_of is None


def test_missing_everything_reports_gaps_and_leaves_band_empty():
    quote = _PartialQuote(
        price=None,
        prev_close=None,
        limit_up=None,
        limit_down=None,
        as_of=None,
    )
    band = effective_band(GEM, Side.BUY, quote, _book())

    assert band.gaps == ("quote.no_prev_close", "quote.no_cage_basis")
    assert (band.limit_up, band.limit_down) == (None, None)
    assert (band.cage_lo, band.cage_hi) == (None, None)
    assert (band.effective_lo, band.effective_hi) == (None, None)
    assert band.basis == "none"
    assert check_price(GEM, Side.BUY, Decimal("10.00"), quote, _book()) == []


def test_half_missing_limit_is_treated_as_no_limit():
    quote = _PartialQuote(
        price=Decimal("10.00"),
        prev_close=Decimal("10.00"),
        limit_up=None,
        limit_down=Decimal("9.00"),
        as_of=NOW,
    )
    band = effective_band(MAIN, Side.BUY, quote, _book())

    assert band.gaps == ("quote.no_limit",)
    assert (band.limit_up, band.limit_down) == (None, None)
    assert (band.effective_lo, band.effective_hi) == (None, None)
    assert check_price(MAIN, Side.BUY, Decimal("120.00"), quote, _book()) == []


def test_quote_view_is_accepted_as_quote_like():
    quote = _quote()
    band = effective_band(MAIN, Side.BUY, quote, _book())
    assert isinstance(band, PriceBand)
    assert band.as_of == quote.as_of


@pytest.mark.parametrize("code", [MAIN, GEM, STAR])
@pytest.mark.parametrize("side", [Side.BUY, Side.SELL])
@pytest.mark.parametrize(
    ("asks", "bids"),
    [
        ((), ()),
        ((("10.00", 100),), (("9.99", 100),)),
        ((("100.00", 100),), (("99.99", 100),)),
    ],
)
@pytest.mark.parametrize(
    ("limit_up", "limit_down", "last_price", "prev_close"),
    [
        ("11.00", "9.00", "10.00", "10.00"),
        (None, None, "10.00", "10.00"),
        ("120.00", "80.00", "100.00", None),
        (None, "9.00", None, "10.00"),
    ],
)
def test_new_check_price_matches_legacy_signature(
    code, side, asks, bids, limit_up, limit_down, last_price, prev_close
):
    """重构前后判定等价：新函数 vs 重构前逻辑的逐字复刻。"""
    book = _book(asks=asks, bids=bids)
    quote = _quote(
        price=last_price,
        prev_close=prev_close,
        limit_up=limit_up,
        limit_down=limit_down,
    )
    for price in (
        "7.83",
        "8.00",
        "8.82",
        "9.00",
        "10.00",
        "10.20",
        "11.00",
        "11.22",
        "12.00",
        "120.01",
    ):
        expected = _legacy_check_price(
            code,
            side=side,
            price=Decimal(price),
            limit_up=quote.limit_up,
            limit_down=quote.limit_down,
            book=book,
            last_price=quote.price,
            prev_close=quote.prev_close,
        )
        actual = check_price(code, side, Decimal(price), quote, book)
        assert actual == expected, (code, side, price, actual, expected)
        # 旧签名适配器也必须给出同一结果。
        assert matching.check_price(
            code,
            side=side,
            price=Decimal(price),
            limit_up=quote.limit_up,
            limit_down=quote.limit_down,
            book=book,
            last_price=quote.price,
            prev_close=quote.prev_close,
        ) == expected


def test_legacy_price_cage_delegates_to_effective_band():
    book = _book(asks=[("9.01", 100)], bids=[("9.00", 100)])
    cage = matching.price_cage(GEM, side=Side.SELL, book=book)
    band = effective_band(GEM, Side.SELL, _quote(), book)
    assert cage is not None
    assert (cage.lo, cage.hi) == (band.cage_lo, band.cage_hi)
    assert matching.price_cage(MAIN, side=Side.SELL, book=book) is None
