"""数据源解析单测：用固定报文 fixture，不依赖网络（docs/testing.md）。"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from app.marketdata.infrastructure.eastmoney import EastmoneyAdapter
from app.marketdata.infrastructure.tencent import TencentAdapter
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.result import jsonable, ok
from app.shared.kernel.time import CN_TZ

INGESTED = datetime(2026, 11, 18, 15, 30, tzinfo=CN_TZ)


def test_parse_quote():
    data = {
        "f43": 11.0,
        "f44": 11.30,
        "f45": 10.80,
        "f46": 10.90,
        "f47": 123456,   # 手
        "f48": 138000000.0,
        "f57": "600000",
        "f58": "浦发银行",
        "f59": 2,
        "f60": 10.00,
        "f86": 1763448600,
        "f169": 1.0,
        "f170": 10.0,
    }
    quote = EastmoneyAdapter.parse_quote(data, ingested_at=INGESTED)
    assert quote.code == "600000"
    assert quote.price == Decimal("11.0")
    assert quote.limit_up == Decimal("11.00")
    assert quote.limit_down == Decimal("9.00")
    assert quote.volume == 12345600          # 手 → 股
    assert quote.change_pct == Decimal("0.1000")


def test_parse_quote_missing_price_raises_gap():
    with pytest.raises(DataUnavailable):
        EastmoneyAdapter.parse_quote(
            {"f57": "600000", "f58": "浦发银行", "f43": "-", "f60": 10.0},
            ingested_at=INGESTED,
        )


def test_parse_ranking_item():
    # 东财 clist/get 样例响应的一行（fltt=2 口径）
    row = {
        "f2": 11.0,
        "f3": 10.0,        # 涨跌幅 % → 比例 0.1000
        "f5": 123456,      # 手 → 股
        "f6": 138000000.0,
        "f8": 1.5,         # 换手率 % → 比例 0.0150
        "f12": "600000",
        "f14": "浦发银行",
        "f124": 1763448600,
    }
    item = EastmoneyAdapter.parse_ranking_item(row, ingested_at=INGESTED)
    assert item.code == "600000"
    assert item.name == "浦发银行"
    assert item.price == Decimal("11.0")
    assert item.change_pct == Decimal("0.1000")
    assert item.volume == 12345600          # 手 → 股
    assert item.amount == Decimal("138000000.0")
    assert item.turnover_rate == Decimal("0.0150")
    assert item.as_of is not None


def test_parse_ranking_item_missing_fields_stay_none():
    # 停牌股：东财用 "-" 表示缺失，解析为 None（gap），不得填 0
    row = {"f2": "-", "f3": "-", "f5": "-", "f6": "-", "f8": "-", "f12": "000001", "f14": "平安银行"}
    item = EastmoneyAdapter.parse_ranking_item(row, ingested_at=INGESTED)
    assert item.price is None
    assert item.change_pct is None
    assert item.volume is None
    assert item.amount is None
    assert item.turnover_rate is None
    payload = item.to_payload()
    assert payload["price"] is None
    assert payload["volume"] is None


def test_parse_ranking_item_missing_code_raises():
    with pytest.raises(DataUnavailable):
        EastmoneyAdapter.parse_ranking_item(
            {"f12": "-", "f14": "无代码"}, ingested_at=INGESTED
        )


def test_parse_kline():
    row = "2026-11-18,10.00,11.00,11.20,9.90,12345,135000000.0,1.0,1.0,1.0,1.0"
    bar = EastmoneyAdapter.parse_kline(row, code="600000", ingested_at=INGESTED)
    assert bar.trade_date == date(2026, 11, 18)
    assert bar.close == Decimal("11.00")
    assert bar.volume == 1234500


def test_parse_zt_stock_scales_price_and_pct():
    row = {
        "c": "600000",
        "n": "浦发银行",
        "p": 11000,        # ÷1000 → 11.00
        "zdp": 1000,       # ÷100 → 10%
        "hs": 500,         # ÷100 → 5%
        "fund": 100000000,
        "lbc": 3,
        "zbc": 1,
        "fbt": "093000",
        "lbt": "093100",
        "hybk": "银行",
    }
    as_of = datetime(2026, 11, 18, 15, 5, tzinfo=CN_TZ)
    stock = EastmoneyAdapter.parse_zt_stock(
        row, trade_date=date(2026, 11, 18), as_of=as_of, ingested_at=INGESTED
    )
    assert stock.price == Decimal(11)
    assert stock.change_pct == Decimal(10)
    assert stock.turnover_pct == Decimal(5)
    assert stock.limit_days == 3
    assert stock.first_limit_time is not None
    assert stock.first_limit_time.hour == 9


def test_parse_zt_stock_missing_code_raises():
    with pytest.raises(DataUnavailable):
        EastmoneyAdapter.parse_zt_stock(
            {"n": "无代码"},
            trade_date=date(2026, 11, 18),
            as_of=INGESTED,
            ingested_at=INGESTED,
        )


def test_parse_dragon_tiger():
    row = {
        "SECURITY_CODE": "300750",
        "SECURITY_NAME_ABBR": "宁德时代",
        "BILLBOARD_NET_AMT": 12345678.9,
        "EXPLANATION": "日涨幅达到 15%",
    }
    item = EastmoneyAdapter.parse_dragon_tiger(
        row, trade_date=date(2026, 11, 18), as_of=INGESTED, ingested_at=INGESTED
    )
    assert item.code == "300750"
    assert item.net_buy == Decimal("12345678.9")
    assert item.reason.startswith("日涨幅")


def _tencent_body() -> str:
    parts = ["0"] * 50
    parts[0] = "1"
    parts[1] = "浦发银行"
    parts[2] = "600000"
    parts[3] = "11.00"
    parts[4] = "10.00"
    parts[5] = "10.90"
    parts[6] = "123456"
    for i, (price, qty) in enumerate(
        [("10.99", "100"), ("10.98", "200"), ("10.97", "300"), ("10.96", "400"), ("10.95", "500")]
    ):
        parts[9 + i * 2], parts[10 + i * 2] = price, qty
    for i, (price, qty) in enumerate(
        [("11.01", "110"), ("11.02", "120"), ("11.03", "130"), ("11.04", "140"), ("11.05", "150")]
    ):
        parts[19 + i * 2], parts[20 + i * 2] = price, qty
    parts[30] = "20261118150000"
    return f'v_sh600000="{"~".join(parts)}";'


def test_parse_tencent_depth():
    depth = TencentAdapter.parse_depth(_tencent_body(), code="600000")
    assert depth.code == "600000"
    assert len(depth.bids) == 5
    assert len(depth.asks) == 5
    assert depth.bids[0].price == Decimal("10.99")
    assert depth.bids[0].qty == 10000        # 手 → 股
    assert depth.asks[0].price == Decimal("11.01")
    assert depth.ts.hour == 15 and depth.ts.minute == 0


def test_parse_tencent_invalid_payload_raises():
    with pytest.raises(DataUnavailable):
        TencentAdapter.parse_depth("v_pv_none_match=1;", code="600000")


def test_tool_result_serializes_decimals_and_dates():
    result = ok(
        {"price": Decimal("11.00"), "trade_date": date(2026, 11, 18)},
        evidence="fixture",
        as_of=INGESTED,
    ).to_dict()
    assert result["fact"]["price"] == "11.00"
    assert result["fact"]["trade_date"] == "2026-11-18"
    assert result["as_of"].startswith("2026-11-18T15:30")
    assert jsonable(Decimal("1.5")) == "1.5"
