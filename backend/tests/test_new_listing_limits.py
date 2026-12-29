"""新股 / 无涨跌幅标的的涨跌停价（item 190）。

口径来源 `docs/trading-rules-reference.md` §2：
- 北交所新股上市首日无涨跌幅；
- 科创板（2019-07-22 起）、创业板（2020-08-24 注册制改革起）新股前 5 个交易日无涨跌幅；
- 主板注册制新股（2023-02 全面注册制起）前 5 个交易日无涨跌幅。

硬约束：**拿不到上市日必须退回板块比例**，不能把「未知」当首日。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.shared.kernel.trading_rules import (
    REGISTRATION_IPO_START,
    ListingPosition,
    has_price_limit,
    limit_prices,
    no_limit_sessions,
)

D = Decimal


def test_bse_first_day_has_no_limit_then_recovers_30pct():
    day1 = limit_prices(D("39.10"), "920067", "某北交所新股", listing_trade_index=1)
    assert (day1.up, day1.down) == (None, None)
    day2 = limit_prices(
        D("39.10"), "920067", "某北交所新股", listing_trade_index=2, listed_date=date(2026, 11, 23)
    )
    assert day2.up == D("50.83")
    assert day2.down == D("27.37")


def test_gem_first_five_days_no_limit_then_20pct():
    for index in range(1, 6):
        limits = limit_prices(
            D("10.00"), "301718", "某创业板新股", listing_trade_index=index, listed_date=date(2026, 10, 22)
        )
        assert (limits.up, limits.down) == (None, None), index
    recovered = limit_prices(
        D("10.00"), "301718", "某创业板新股", listing_trade_index=6, listed_date=date(2026, 10, 22)
    )
    assert recovered.up == D("12.00")
    assert recovered.down == D("8.00")


def test_star_first_five_days_no_limit_then_20pct():
    assert limit_prices(
        D("100.00"), "688827", "某科创板新股", listing_trade_index=5, listed_date=date(2026, 11, 10)
    ).up is None
    assert limit_prices(
        D("100.00"), "688827", "某科创板新股", listing_trade_index=6, listed_date=date(2026, 11, 10)
    ).up == D("120.00")


def test_main_board_registered_ipo_first_five_days_no_limit():
    for index in range(1, 6):
        limits = limit_prices(
            D("84.55"), "001381", "某主板新股", listing_trade_index=index, listed_date=date(2026, 11, 3)
        )
        assert (limits.up, limits.down) == (None, None), index
    assert limit_prices(
        D("84.55"), "001381", "某主板新股", listing_trade_index=6, listed_date=date(2026, 11, 3)
    ).up == D("93.01")


def test_main_board_pre_registration_ipo_is_untouched():
    """2023-02 全面注册制之前上市的主板新股，首日仍有 ±10%（44% 口径不在本次范围）。"""
    limits = limit_prices(
        D("10.00"), "603283", "老新股", listing_trade_index=1, listed_date=date(2017, 12, 25)
    )
    assert limits.up == D("11.00")
    assert limits.down == D("9.00")
    assert date(2017, 12, 25) < REGISTRATION_IPO_START


def test_gem_before_registration_reform_is_untouched():
    """创业板 2020-08-24 注册制改革前的新股首日不是无涨跌幅，不能被新规则放开。"""
    limits = limit_prices(
        D("10.00"), "300750", "老创业板", listing_trade_index=2, listed_date=date(2018, 6, 11)
    )
    assert limits.up == D("12.00")
    assert no_limit_sessions("300750", listed_date=date(2018, 6, 11)) == 0


def test_unknown_listing_falls_back_to_board_pct():
    """拿不到上市日 → 按板块比例，绝不把未知当首日。"""
    for code, name, pct in [
        ("920067", "北交所", D("1.30")),
        ("301718", "创业板", D("1.20")),
        ("001381", "主板", D("1.10")),
        ("600000", "ST 浦发", D("1.10")),
    ]:
        limits = limit_prices(D("10.00"), code, name)
        assert limits.up == (D("10.00") * pct).quantize(D("0.01")), code
        assert limits.down is not None
    # 只给 index 不给 listed_date 时，创业板窗口仍成立（调用方明确说这是第 3 个交易日）
    assert limit_prices(D("10.00"), "301718", "创业板", listing_trade_index=3).up is None


def test_has_price_limit_and_window_table():
    assert no_limit_sessions("920067") == 1
    assert no_limit_sessions("300750") == 5
    assert no_limit_sessions("688981") == 5
    assert no_limit_sessions("600000") == 0
    assert no_limit_sessions("001381", listed_date=date(2026, 11, 3)) == 5

    assert has_price_limit("600000", listing_trade_index=None) is True
    assert has_price_limit("920067", listing_trade_index=1) is False
    assert has_price_limit("920067", listing_trade_index=2) is True
    assert has_price_limit("300750", listing_trade_index=6) is True


def test_listing_position_default_is_unknown():
    assert ListingPosition() == ListingPosition(trade_index=None, listed_date=None)


@pytest.mark.parametrize(
    ("code", "name", "prev", "up", "down"),
    [
        ("600000", "浦发银行", "10.00", "11.00", "9.00"),
        ("600000", "ST 浦发", "10.00", "11.00", "9.00"),
        ("300750", "宁德时代", "10.00", "12.00", "8.00"),
        ("688981", "中芯国际", "10.00", "12.00", "8.00"),
        ("830799", "艾融软件", "10.00", "13.00", "7.00"),
        ("920067", "北交所", "10.00", "13.00", "7.00"),
    ],
)
def test_plain_regression_ordinary_stocks_unchanged(code, name, prev, up, down):
    """回归闸门：不给上市信息时，普通股票逐字等于改动前的口径。"""
    limits = limit_prices(D(prev), code, name)
    assert isinstance(limits.up, Decimal) and isinstance(limits.down, Decimal)
    assert limits.up == D(up)
    assert limits.down == D(down)
