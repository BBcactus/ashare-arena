"""交易规则精确单测（docs/testing.md + docs/trading-rules-reference.md）。"""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.trading_rules import (
    Board,
    Side,
    board_of,
    calc_fee,
    is_stock_code,
    limit_prices,
    lot_rule,
    normalize_code,
    round_price,
    validate_buy_qty,
    validate_sell_qty,
)


def test_normalize_code_strips_prefix_and_suffix():
    assert normalize_code("sh600000") == "600000"
    assert normalize_code("000001.SZ") == "000001"
    assert normalize_code("1") == "000001"
    with pytest.raises(InvalidArgument):
        normalize_code("abcdef")
    with pytest.raises(InvalidArgument):
        normalize_code("1234567")


def test_is_stock_code_rejects_index_and_breadth_targets():
    """自选表里的指数短键 / 涨跌家数不是个股代码：消费侧按这个谓词过滤。"""
    assert is_stock_code("600000")
    assert is_stock_code("sh600000")
    assert is_stock_code("000001.SZ")
    assert not is_stock_code("market")
    assert not is_stock_code("breadth")
    assert not is_stock_code("hs300")
    assert not is_stock_code("sh")
    assert not is_stock_code("1234567")
    assert not is_stock_code("")
    assert not is_stock_code(None)


def test_board_of():
    # 主板：600/601/603/605 沪、000/001/002/003 深、900 沪 B 股
    assert board_of("600000") is Board.MAIN
    assert board_of("000001") is Board.MAIN
    assert board_of("001979") is Board.MAIN
    assert board_of("002594") is Board.MAIN
    assert board_of("900901") is Board.MAIN
    # 创业板：300 / 301（注册制新号段）
    assert board_of("300750") is Board.GEM
    assert board_of("301269") is Board.GEM
    # 科创板：688 / 689（CDR）
    assert board_of("688981") is Board.STAR
    assert board_of("689009") is Board.STAR
    # 北交所：4/8 开头与 920 新号段
    assert board_of("430047") is Board.BSE
    assert board_of("830799") is Board.BSE
    assert board_of("920001") is Board.BSE


def test_limit_prices_main_board_10pct():
    up, down = limit_prices(Decimal("10.00"), "600000", "浦发银行")
    assert up == Decimal("11.00")
    assert down == Decimal("9.00")


def test_limit_prices_st_10pct():
    # 沪深主板 ST/*ST 2026-07-06 起由 5% 调到 10%，与普通主板同比例。
    up, down = limit_prices(Decimal("10.00"), "600000", "ST 浦发")
    assert up == Decimal("11.00")
    assert down == Decimal("9.00")


def test_limit_prices_gem_star_20pct():
    assert limit_prices(Decimal("10.00"), "300750", "宁德时代")[0] == Decimal("12.00")
    assert limit_prices(Decimal("10.00"), "688981", "中芯国际")[0] == Decimal("12.00")


def test_limit_prices_bse_30pct():
    assert limit_prices(Decimal("10.00"), "830799", "艾融软件")[0] == Decimal("13.00")


def test_limit_prices_bse_floors_limit_up_and_ceils_limit_down():
    # 北交所口径：涨停向下取整、跌停向上取整（不是四舍五入）。
    # 样本来自交易所行情字段（腾讯 qt.gtimg.cn f47/f48）与 zt_pool 实证：
    # 2026-11-24 复核 60 只北交所，涨停分叉 29 只全为 floor、跌停分叉 22 只全为 ceil，0 例四舍五入。
    assert limit_prices(Decimal("9.65"), "920489", None) == (Decimal("12.54"), Decimal("6.76"))
    assert limit_prices(Decimal("32.53"), "920162", None) == (Decimal("42.28"), Decimal("22.78"))
    assert limit_prices(Decimal("11.23"), "920489", None) == (Decimal("14.59"), Decimal("7.87"))
    # 830799 是 4/8 开头的北交所代码，同样走 floor/ceil
    assert limit_prices(Decimal("9.65"), "830799", None) == (Decimal("12.54"), Decimal("6.76"))


def test_limit_prices_main_and_gem_still_round_half_up():
    # 沪深创科在同样的分叉样本上必须仍然是四舍五入，不能被北交所口径带偏。
    assert limit_prices(Decimal("5.79"), "600000", "浦发银行") == (Decimal("6.37"), Decimal("5.21"))
    assert limit_prices(Decimal("28.68"), "300750", "宁德时代") == (Decimal("34.42"), Decimal("22.94"))


def test_limit_price_rounds_half_up_to_cent():
    # 10.05 × 1.1 = 11.055 → 11.06（四舍五入到分，不是银行家舍入）
    assert limit_prices(Decimal("10.05"), "600000", "浦发银行")[0] == Decimal("11.06")
    assert round_price(Decimal("11.055")) == Decimal("11.06")


def test_lot_rules():
    assert lot_rule("600000").min_lot == 100
    assert lot_rule("300750").min_lot == 100
    assert lot_rule("688981").min_lot == 200
    assert lot_rule("688981").step == 1
    assert lot_rule("830799").min_lot == 100
    assert lot_rule("830799").step == 1  # 北交：100 股起，1 股递增
    assert validate_buy_qty("830799", 101) == (True, None)


def test_validate_buy_qty():
    assert validate_buy_qty("600000", 200) == (True, None)
    ok, reason = validate_buy_qty("600000", 150)
    assert not ok and "100" in reason
    assert validate_buy_qty("688981", 200) == (True, None)
    assert validate_buy_qty("688981", 201) == (True, None)
    ok, reason = validate_buy_qty("688981", 199)
    assert not ok and "200" in reason


def test_validate_sell_qty_allows_odd_lot_only_when_selling_all():
    assert validate_sell_qty("600000", 150, 150) == (True, None)
    ok, reason = validate_sell_qty("600000", 150, 500)
    assert not ok and "零股" in reason
    assert validate_sell_qty("600000", 300, 500) == (True, None)


def test_fee_buy():
    fee = calc_fee(Side.BUY, Decimal(100000))
    assert fee.commission == Decimal("25.00")   # 万 2.5
    assert fee.stamp_tax == Decimal("0.00")     # 买入免印花税
    assert fee.transfer_fee == Decimal("1.00")  # 0.001%
    assert fee.total == Decimal("26.00")


def test_fee_sell_includes_stamp_tax():
    fee = calc_fee("sell", Decimal(100000))
    assert fee.commission == Decimal("25.00")
    assert fee.stamp_tax == Decimal("50.00")    # 0.05%
    assert fee.transfer_fee == Decimal("1.00")
    assert fee.total == Decimal("76.00")


def test_fee_min_commission():
    fee = calc_fee(Side.BUY, Decimal(1000))
    assert fee.commission == Decimal("5.00")    # 万 2.5 = 0.25 → 最低 5
