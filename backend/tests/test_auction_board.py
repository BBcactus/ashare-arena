"""竞价榜用例：昨收回填、强弱分档、快照判定（纯内存）。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal

from app.marketdata.application.board_history import GetAuctionBoard
from app.shared.kernel.trading_rules import ListingPosition


class _Repo:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    async def auction_board(self, *, trade_date, limit):
        return {"trade_date": trade_date, "rows": self.rows}


def _scope(repo: _Repo):
    @asynccontextmanager
    async def _cm():
        yield repo

    return _cm


def _row(code: str, price: str, prev: str | None, amount: str | None, name: str = "测试") -> dict:
    return {
        "code": code,
        "name": name,
        "auction_price": Decimal(price),
        "prev_close": Decimal(prev) if prev else None,
        "change_pct": None,
        "limit_up": None,
        "is_limit": None,
        "auction_volume": 100,
        "auction_amount": Decimal(amount) if amount else None,
        "match_ratio": None,
        "captured_at": None,
        "name_pinyin": None,
        "name_initials": None,
    }


def test_change_pct_and_buckets():
    repo = _Repo(
        [
            _row("600000", "11.00", "10.00", "1000"),  # +10%
            _row("600001", "10.20", "10.00", "500"),  # +2%
            _row("600002", "9.60", "10.00", "300"),  # -4%
        ]
    )
    result = asyncio.run(GetAuctionBoard(_scope(repo)).execute(limit=100))
    fact = result.fact
    assert fact is not None
    summary = fact["summary"]
    assert summary["count"] == 3
    assert summary["counts"]["up5"] == 1
    assert summary["counts"]["up0"] == 1
    assert summary["counts"]["down3"] == 1
    assert summary["limit_count"] == 1  # 11.00 打到主板涨停价
    assert summary["is_snapshot"] is True
    assert summary["amount"] == Decimal(1800)
    assert Decimal(fact["rows"][0]["limit_up"]) == Decimal("11.00")


def test_rows_without_prev_close_are_not_filled_with_zero():
    repo = _Repo([_row("600000", "10.00", None, None)])
    fact = asyncio.run(GetAuctionBoard(_scope(repo)).execute()).fact
    assert fact is not None
    assert fact["rows"][0]["change_pct"] is None
    assert fact["rows"][0]["limit_up"] is None
    assert fact["summary"]["is_snapshot"] is False
    assert fact["summary"]["avg_pct"] is None


def test_empty_day_is_gap():
    result = asyncio.run(GetAuctionBoard(_scope(_Repo([]))).execute())
    assert result.fact is None
    assert result.gap == "auction.empty"


def test_keyword_matches_initials_and_pinyin():
    repo = _Repo(
        [
            _row("002519", "11.00", "10.00", "1000", name="银河电子"),
            _row("600000", "11.00", "10.00", "900", name="浦发银行"),
        ]
    )
    by_initials = asyncio.run(GetAuctionBoard(_scope(repo)).execute(limit=100, q="yhdz"))
    assert [row["code"] for row in by_initials.fact["rows"]] == ["002519"]
    by_pinyin = asyncio.run(GetAuctionBoard(_scope(repo)).execute(limit=100, q="pufa"))
    assert [row["code"] for row in by_pinyin.fact["rows"]] == ["600000"]


# ---------------------------------------------------------------- 上市初期无涨跌幅（item 190）


class _Listing:
    def __init__(self, positions_by_code: dict[str, object], day=None) -> None:
        self._positions = positions_by_code
        self.day = day

    async def positions(self, codes, trade_date):
        self.day = trade_date
        return self._positions

    async def position(self, code, trade_date):
        return self._positions.get(code, ListingPosition())


def test_listing_day_has_no_limit_up():
    """920067 上市首日竞价 +66%：无涨跌幅 → limit_up 为空、不算涨停。"""
    repo = _Repo([_row("920067", "39.10", "23.52", "1000", name="某北交所新股")])
    listing = _Listing({"920067": ListingPosition(1, date(2026, 11, 23))})
    fact = asyncio.run(
        GetAuctionBoard(_scope(repo), listing).execute(trade_date=date(2026, 11, 23))
    ).fact
    assert fact is not None
    assert fact["rows"][0]["limit_up"] is None
    assert fact["rows"][0]["is_limit"] is False
    assert fact["summary"]["limit_count"] == 0


def test_listing_unknown_keeps_board_pct():
    """回归：解析不到上市日时，普通股票涨停价与 is_limit 一字未变。"""
    repo = _Repo([_row("600000", "11.00", "10.00", "1000")])
    listing = _Listing({})  # 空映射 = 未知
    fact = asyncio.run(GetAuctionBoard(_scope(repo), listing).execute()).fact
    assert fact is not None
    assert Decimal(fact["rows"][0]["limit_up"]) == Decimal("11.00")
    assert fact["rows"][0]["is_limit"] is True
