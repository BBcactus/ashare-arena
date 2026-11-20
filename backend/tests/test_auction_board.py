"""竞价榜用例：昨收回填、强弱分档、快照判定（纯内存）。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal

from app.marketdata.application.board_history import GetAuctionBoard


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
