"""数据源解析单测：用固定报文 fixture，不依赖网络（docs/testing.md）。"""
from __future__ import annotations

from datetime import UTC, date, datetime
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


# ---------------------------------------------------------------- 历史口径补齐
def test_parse_zt_stock_keeps_lianban_and_seal_ratio():
    row = {
        "c": "002242",
        "n": "九阳股份",
        "p": 31210,          # ÷1000
        "zdp": 10.01,
        "lbc": 3,
        "fbt": 92500,
        "lbt": 144757,
        "fund": 64486788.0,
        "ltsz": 23774705156.25,
        "zbc": 13,
        "hs": 23.74,
        "amount": 5129187840.0,
        "hybk": "家电",
        "zttj": {"days": 3, "ct": 2},
    }
    stock = EastmoneyAdapter.parse_zt_stock(
        row, trade_date=date(2026, 11, 19), as_of=INGESTED, ingested_at=INGESTED
    )
    assert stock.price == Decimal("31.21")
    assert stock.board_count == 3
    assert stock.zt_stat == "3日2板"
    assert stock.seal_ratio == Decimal("0.0027")
    assert stock.float_cap == Decimal("23774705156.25")
    assert stock.to_payload()["board_count"] == 3


def test_parse_zb_and_dt_and_sprint():
    zb = EastmoneyAdapter.parse_zb_stock(
        {"c": "000889", "n": "中嘉博创", "p": 3580, "zdp": 5.91, "hs": 26.15, "zbc": 12, "fbt": 92500},
        trade_date=date(2026, 11, 19),
        as_of=INGESTED,
        ingested_at=INGESTED,
    )
    assert zb.price == Decimal("3.58")
    assert zb.break_count == 12
    assert zb.turnover_pct == Decimal("0.2615")

    dt = EastmoneyAdapter.parse_dt_stock(
        {"c": "301010", "n": "晶雪节能", "p": 19920, "zdp": -20.0, "hs": 17.17, "days": 2},
        trade_date=date(2026, 11, 19),
        as_of=INGESTED,
        ingested_at=INGESTED,
    )
    assert dt.days == 2
    assert dt.price == Decimal("19.92")

    sp = EastmoneyAdapter.parse_sprint_stock(
        {"c": "600000", "n": "浦发银行", "p": 10700, "zdp": 7.5, "hs": 3.2},
        trade_date=date(2026, 11, 19),
        as_of=INGESTED,
        ingested_at=INGESTED,
    )
    assert sp.change_pct == Decimal("0.075")
    assert sp.turnover_pct == Decimal("0.032")


def test_parse_ulist_quote_uses_ulist_field_numbers():
    quote = EastmoneyAdapter.parse_ulist_quote(
        {
            "f2": 10.70,
            "f3": 1.23,
            "f5": 123456,   # 手
            "f6": 130000000.0,
            "f12": "600000",
            "f14": "浦发银行",
            "f15": 10.80,
            "f16": 10.50,
            "f17": 10.55,
            "f18": 10.57,
            "f124": 1763541600,
        },
        ingested_at=INGESTED,
    )
    assert quote.code == "600000"
    assert quote.price == Decimal("10.70")
    assert quote.change_pct == Decimal("0.0123")
    assert quote.volume == 12345600
    assert quote.limit_up == Decimal("11.63")


def test_parse_lhb_detail_marks_institution_and_north():
    seats = {
        "buy": [
            EastmoneyAdapter._parse_lhb_seat(
                {"OPERATEDEPT_NAME": "机构专用", "BUY": 50000000, "SELL": 0, "NET": 50000000},
                side="buy",
            ),
            EastmoneyAdapter._parse_lhb_seat(
                {"OPERATEDEPT_NAME": "沪股通专用", "BUY": 20000000, "SELL": 0, "NET": 20000000},
                side="buy",
            ),
        ],
        "sell": [
            EastmoneyAdapter._parse_lhb_seat(
                {"OPERATEDEPT_NAME": "机构专用", "BUY": 0, "SELL": 10000000, "NET": -10000000},
                side="sell",
            ),
        ],
    }
    detail = EastmoneyAdapter.parse_lhb_detail(
        {
            "SECURITY_CODE": "600000",
            "SECURITY_NAME_ABBR": "浦发银行",
            "CLOSE_PRICE": 10.7,
            "CHANGE_RATE": 9.98,
            "TURNOVERRATE": 5.12,
            "ACCUM_AMOUNT": 1300000000.0,
            "BILLBOARD_BUY_AMT": 70000000,
            "BILLBOARD_SELL_AMT": 10000000,
            "BILLBOARD_NET_AMT": 60000000,
            "EXPLANATION": "日涨幅偏离值达7%",
        },
        trade_date=date(2026, 11, 18),
        as_of=INGESTED,
        ingested_at=INGESTED,
        seats=seats,
    )
    assert detail.code == "600000"
    assert detail.change_pct == Decimal("0.0998")
    assert detail.turnover_rate == Decimal("0.0512")
    assert detail.net_buy == Decimal(60000000)
    assert detail.buy_inst == Decimal(50000000)
    assert detail.sell_inst == Decimal(10000000)
    assert [seat.seat_type for seat in detail.seats_buy] == ["inst", "north"]
    assert len(detail.to_payload()["seats_sell"]) == 1


def test_parse_lhb_detail_falls_back_to_buy_minus_sell_when_net_column_absent():
    """上游不返回 `BILLBOARD_NET_AMT` 时，净额必须由买额减卖额得出，不能当 0（第 20 轮 K20-4 补的牙齿）。

    锁的是 `parse_lhb_detail` 里的回退分支 `net_buy=net if net is not None else buy_amount -
    sell_amount`：`net` 为 None 时 `net_buy` 必须等于两个局部量之差。把回退改成 `Decimal(0)`
    （「缺列当 0」）本用例必红——那既违「缺数据写 gap 不当 0」的铁律，也正是 docstring 曾误写
    `buy-sell` 所指向的那条无覆盖分支。
    """
    buy_amt = 70000000      # 报文联额与断言共用同一处字面量，改数只需改这里（第 22 轮 I-4）
    sell_amt = 10000000
    detail = EastmoneyAdapter.parse_lhb_detail(
        {
            "SECURITY_CODE": "600000",
            "SECURITY_NAME_ABBR": "浦发银行",
            "CLOSE_PRICE": 10.7,
            "CHANGE_RATE": 9.98,
            "TURNOVERRATE": 5.12,
            "ACCUM_AMOUNT": 1300000000.0,
            "BILLBOARD_BUY_AMT": buy_amt,
            "BILLBOARD_SELL_AMT": sell_amt,
            "EXPLANATION": "日涨幅偏离值达7%",
        },
        trade_date=date(2026, 11, 18),
        as_of=INGESTED,
        ingested_at=INGESTED,
    )
    assert detail.buy_amt == Decimal(buy_amt)
    assert detail.sell_amt == Decimal(sell_amt)
    assert detail.net_buy != Decimal(0), "净额缺列被当成 0，违「缺数据不当 0」"
    assert detail.net_buy == Decimal(buy_amt) - Decimal(sell_amt)


def test_parse_lhb_detail_converts_string_net_column_to_decimal():
    """上游把净额列回成字符串时，`net_buy` 必须归一为 Decimal，不能让字符串原样穿透（第 22 轮 I-1）。

    锁的是 `parse_lhb_detail` 里 `net = _dec(row.get("BILLBOARD_NET_AMT"))` 的类型归一：`_dec`
    经 `_num` 对字符串走 `float(text)`，故 `"630000000.0"` 变 `Decimal`。把该行改成
    `net = row.get("BILLBOARD_NET_AMT")`（去掉 `_dec`）本用例必红——`LhbDetail` 是
    `@dataclass(frozen=True, slots=True)` 且无 `__post_init__`，字符串会一路穿透到 `net_buy`。
    净额串刻意取 `"630000000.0"`：既 ≠ 买额 − 卖额（60000000），也 ≠ `ACCUM_AMOUNT`
    （1300000000.0），故「取 `BILLBOARD_NET_AMT` 列」「换取累计成交列」「走回退分支」三态
    互斥、任一被写入都必红（第 24 轮 C24-6 乙案；改前净额串与 `ACCUM_AMOUNT` 同值，
    换列变异测不出，「用净额列」这层含义当时不在判据内）。
    它与 `test_parse_lhb_detail_falls_back_to_buy_minus_sell_when_net_column_absent` 各锁一条分支。
    """
    buy_amt = 70000000
    sell_amt = 10000000
    detail = EastmoneyAdapter.parse_lhb_detail(
        {
            "SECURITY_CODE": "600000",
            "SECURITY_NAME_ABBR": "浦发银行",
            "CLOSE_PRICE": 10.7,
            "CHANGE_RATE": 9.98,
            "TURNOVERRATE": 5.12,
            "ACCUM_AMOUNT": 1300000000.0,
            "BILLBOARD_BUY_AMT": buy_amt,
            "BILLBOARD_SELL_AMT": sell_amt,
            "BILLBOARD_NET_AMT": "630000000.0",
            "EXPLANATION": "日涨幅偏离值达7%",
        },
        trade_date=date(2026, 11, 18),
        as_of=INGESTED,
        ingested_at=INGESTED,
    )
    got = type(detail.net_buy).__name__
    assert isinstance(detail.net_buy, Decimal), f"净额字符串未归一，net_buy 实际类型 {got}"
    assert detail.net_buy == Decimal("630000000.0"), "净额未取 BILLBOARD_NET_AMT 列值"
    assert detail.net_buy != Decimal(buy_amt) - Decimal(sell_amt), "净额列被回退分支覆盖"


def test_parse_zt_reason_splits_tags_and_keeps_reason():
    from app.marketdata.infrastructure.ths import parse_zt_reason

    row = parse_zt_reason(
        {
            "code": "2242",
            "name": "九阳股份",
            "reason_type": "厨房小家电+机器人投资+“羊”字辈",
            "limit_up_type": "换手板",
            "high_days": "3天2板",
            "first_limit_up_time": 1794293787,
        },
        trade_date=date(2026, 11, 19),
        ingested_at=datetime(2026, 11, 19, 7, 0, tzinfo=UTC),
    )
    assert row.code == "002242"
    assert row.tags == ("厨房小家电", "机器人投资", "“羊”字辈")
    assert row.reason.startswith("厨房小家电+")
    assert row.limit_up_type == "换手板" and row.high_days == "3天2板"
    assert row.first_seal and len(row.first_seal) == 8


def test_parse_daily_bar_stores_change_pct_as_ratio():
    """日线回补：f58 是振幅、f59 是涨跌幅；change_pct 必须存 ratio（1.59% → 0.0159）。"""
    bar = EastmoneyAdapter.parse_daily_bar(
        "2024-01-02,6.63,6.60,6.70,6.58,123456,78901234.00,1.82,1.59",
        code="600000",
        ingested_at=INGESTED,
    )
    assert bar.open == Decimal("6.63") and bar.close == Decimal("6.60")
    assert bar.high == Decimal("6.70") and bar.low == Decimal("6.58")
    assert bar.volume == 12345600  # 东财给手，入库统一为股
    assert bar.amount == Decimal("78901234.00")
    assert bar.change_pct == Decimal("0.0159")


def test_parse_daily_bar_rejects_short_row():
    with pytest.raises(DataUnavailable):
        EastmoneyAdapter.parse_daily_bar(
            "2024-01-02,6.63,6.60", code="600000", ingested_at=INGESTED
        )
