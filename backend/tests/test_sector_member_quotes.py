"""板块成分股行情口径（纯函数）：最新一根日线、停牌/缺数据标记、单位。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.marketdata.application.sector_member_quotes import (
    build_member_quote_rows,
    latest_quote_date,
    member_quote_payload,
)


def _row(
    code: str,
    *,
    trade_date: date | None,
    price: str | None = "11.20",
    turnover_pct: Decimal | None = None,
) -> dict:
    return {
        "sector_code": "BK0475",
        "code": code,
        "name": None,
        "board_name": "银行",
        "price": Decimal(price) if price is not None else None,
        "change_pct": Decimal("0.0512") if price is not None else None,
        "amount": Decimal("123456789.00") if price is not None else None,
        "turnover_pct": turnover_pct,
        "trade_date": trade_date,
    }


def test_latest_quote_date_takes_max_across_members():
    rows = [
        _row("600000", trade_date=date(2026, 11, 19)),
        _row("600001", trade_date=date(2026, 11, 21)),
        _row("600002", trade_date=None),
    ]
    assert latest_quote_date(rows) == date(2026, 11, 21)
    assert latest_quote_date([]) is None
    assert latest_quote_date([_row("600002", trade_date=None)]) is None


def test_member_payload_is_unadjusted_price_and_ratio_units():
    payload = member_quote_payload(_row("600000", trade_date=date(2026, 11, 21)), date(2026, 11, 21))
    assert payload == {
        "sector_code": "BK0475",
        "code": "600000",
        # 名称缺失时回落到代码，前端不会出现 "None"
        "name": "600000",
        "board_name": "银行",
        "price": "11.20",
        # 比例口径：0.0512 = +5.12%
        "change_pct": "0.0512",
        # 元
        "amount": "123456789.00",
        # 仓储算好（turnover_rate），这里只透传；缺值保持 null，不是 0
        "turnover_pct": None,
        "trade_date": "2026-11-21",
        "quote_missing": False,
        "stale": False,
    }


def test_stale_means_older_bar_not_suspension_certainty():
    latest = date(2026, 11, 21)
    suspended = _row("600001", trade_date=date(2026, 11, 15))
    payload = member_quote_payload(suspended, latest)
    assert payload["stale"] is True
    assert payload["trade_date"] == "2026-11-15"
    assert payload["price"] == "11.20"


def test_missing_bar_is_null_not_zero():
    payload = member_quote_payload(_row("200001", trade_date=None, price=None), date(2026, 11, 21))
    assert payload["price"] is None
    assert payload["change_pct"] is None
    assert payload["amount"] is None
    assert payload["trade_date"] is None
    assert payload["quote_missing"] is True
    assert payload["stale"] is False


def test_build_member_quote_rows_summarizes_counts():
    rows = [
        _row("600000", trade_date=date(2026, 11, 21)),
        _row("600001", trade_date=date(2026, 11, 15)),
        _row("200001", trade_date=None, price=None),
    ]
    block = build_member_quote_rows(rows)
    assert block["trade_date"] == "2026-11-21"
    assert block["missing_quote_count"] == 1
    assert block["stale_count"] == 1
    assert block["turnover_missing_count"] == 3
    assert [member["code"] for member in block["members"]] == ["600000", "600001", "200001"]


def test_build_member_quote_rows_passes_turnover_and_counts_missing():
    rows = [
        _row("600000", trade_date=date(2026, 11, 21), turnover_pct=Decimal("0.0150")),
        _row("600001", trade_date=date(2026, 11, 21), turnover_pct=None),
    ]
    block = build_member_quote_rows(rows)
    assert block["members"][0]["turnover_pct"] == "0.0150"
    assert block["members"][1]["turnover_pct"] is None
    assert block["turnover_missing_count"] == 1


def test_build_member_quote_rows_empty():
    block = build_member_quote_rows([])
    assert block == {
        "trade_date": None,
        "members": [],
        "missing_quote_count": 0,
        "stale_count": 0,
        "turnover_missing_count": 0,
    }
