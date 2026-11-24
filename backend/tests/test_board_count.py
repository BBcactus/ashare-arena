"""连板数自证单测（真实案例取自 2026-11 真库）。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.marketdata.domain.board_count import (
    DailyBar,
    count_consecutive_limit_up,
    guess_mismatch_cause,
)

D = Decimal


def _bar(day: str, close: str, change_pct: str | None = None) -> DailyBar:
    return DailyBar(
        trade_date=date.fromisoformat(day),
        close=D(close),
        change_pct=D(change_pct) if change_pct is not None else None,
    )


def test_three_consecutive_boards_main_board():
    bars = [
        _bar("2026-11-12", "9.50"),
        _bar("2026-11-13", "10.00", "0.0526"),
        _bar("2026-11-16", "11.00", "0.1000"),
        _bar("2026-11-17", "12.10", "0.1000"),
        _bar("2026-11-18", "13.31", "0.1000"),
    ]
    result = count_consecutive_limit_up("600000", bars, as_of=date(2026, 11, 18))
    assert result.count == 3
    assert [d.trade_date.isoformat() for d in result.days] == [
        "2026-11-16",
        "2026-11-17",
        "2026-11-18",
    ]
    assert all(d.matched_by == "price" for d in result.days)
    assert result.break_reason == "not_limit_up"


def test_rounding_uses_half_up_not_bankers():
    # 昨收 2.69 → 2.959 → 涨停价 2.96（银行家舍入会得到 2.96 也一样，但 4.125 会分叉）
    bars = [_bar("2026-11-20", "3.75"), _bar("2026-11-23", "4.13", "0.1013")]
    result = count_consecutive_limit_up("002086", bars, as_of=date(2026, 11, 23))
    assert result.count == 1
    assert result.days[0].limit_price == D("4.13")


def test_st_limit_is_five_percent():
    bars = [_bar("2026-11-20", "4.00"), _bar("2026-11-23", "4.20", "0.0500")]
    result = count_consecutive_limit_up(
        "600000", bars, as_of=date(2026, 11, 23), name="*ST 示例"
    )
    assert result.count == 1
    assert result.days[0].limit_pct == D("0.05")


def test_gem_and_bse_limits():
    gem = [_bar("2026-11-20", "10.00"), _bar("2026-11-23", "12.00", "0.2000")]
    assert count_consecutive_limit_up("300750", gem, as_of=date(2026, 11, 23)).count == 1

    bse = [_bar("2026-11-20", "10.00"), _bar("2026-11-23", "13.00", "0.3000")]
    assert count_consecutive_limit_up("830799", bse, as_of=date(2026, 11, 23)).count == 1


def test_bse_limit_price_floors_to_cent():
    # 北交所涨停价向下取整：9.65×1.3=12.545 → 12.54，收盘 12.54 才算涨停（12.55 不是涨停价）。
    # 真实案例：920489 2026-11-17 收 12.54 进 zt_pool。
    bars = [_bar("2026-11-16", "9.65"), _bar("2026-11-17", "12.54", "0.2995")]
    result = count_consecutive_limit_up("920489", bars, as_of=date(2026, 11, 17))
    assert result.count == 1
    assert result.days[0].limit_price == D("12.54")
    assert result.days[0].matched_by == "price"


def test_break_on_non_limit_day():
    bars = [
        _bar("2026-11-17", "10.00"),
        _bar("2026-11-18", "11.00", "0.1000"),
        _bar("2026-11-19", "11.50", "0.0455"),
    ]
    result = count_consecutive_limit_up("600000", bars, as_of=date(2026, 11, 19))
    assert result.count == 0
    assert result.break_reason == "not_limit_up"
    assert "未涨停" in (result.break_detail or "")


def test_suspension_gap_does_not_break_streak():
    """002122 真实序列：11-20 停牌缺 bar，11-23 仍按 11-19 收盘 2.69 算涨停。"""
    bars = [
        _bar("2026-11-19", "2.69"),
        _bar("2026-11-23", "2.96", "0.1004"),
        _bar("2026-11-24", "3.26", "0.1014"),
    ]
    result = count_consecutive_limit_up("002122", bars, as_of=date(2026, 11, 24))
    assert result.count == 2
    assert result.days[0].trade_date == date(2026, 11, 23)
    # 不传全市场日历时不标停牌天数
    assert result.days[0].skipped_sessions == 0


def test_skipped_sessions_annotated_with_market_calendar():
    market_dates = [
        date(2026, 11, 19),
        date(2026, 11, 20),
        date(2026, 11, 23),
        date(2026, 11, 24),
    ]
    bars = [_bar("2026-11-19", "2.69"), _bar("2026-11-23", "2.96", "0.1004")]
    result = count_consecutive_limit_up(
        "002122", bars, as_of=date(2026, 11, 23), market_dates=market_dates
    )
    assert result.count == 1
    assert result.days[0].skipped_sessions == 1


def test_ex_dividend_falls_back_to_change_pct():
    """603040 真实序列：11-23 为 XD 除息日，原始价 30.17→33.08 只有 9.645%，
    但上游 change_pct=10.01%（除息参考价 30.07），应按涨停计。"""
    bars = [
        _bar("2026-11-20", "30.17"),
        _bar("2026-11-23", "33.08", "0.1001"),
        _bar("2026-11-24", "36.39", "0.1001"),
    ]
    result = count_consecutive_limit_up(
        "603040", bars, as_of=date(2026, 11, 24), name="新坐标"
    )
    assert result.count == 2
    assert result.days[0].matched_by == "change_pct"
    assert result.days[1].matched_by == "price"


def test_ex_dividend_break_is_flagged_as_corporate_action():
    """除息日 change_pct 没到限制（例如只涨 2%），不应误判涨停，但成因要标出来。"""
    bars = [
        _bar("2026-11-20", "10.00"),
        _bar("2026-11-23", "9.80", "0.0200"),  # 除息 0.2 后参考价 9.60，实际 +2%
    ]
    result = count_consecutive_limit_up("600000", bars, as_of=date(2026, 11, 23))
    assert result.count == 0
    assert result.suspected_corporate_action is True
    assert guess_mismatch_cause(1, result) == "除权除息"


def test_no_bar_on_as_of():
    bars = [_bar("2026-11-20", "10.00"), _bar("2026-11-23", "11.00", "0.1000")]
    result = count_consecutive_limit_up("600000", bars, as_of=date(2026, 11, 24))
    assert result.count == 0
    assert result.break_reason == "no_bar_on_as_of"


def test_history_exhausted_is_not_silently_zero():
    bars = [_bar("2026-11-23", "11.00", "0.1000")]
    result = count_consecutive_limit_up("600000", bars, as_of=date(2026, 11, 23))
    assert result.count == 0
    assert result.break_reason == "no_prev_bar"
    assert guess_mismatch_cause(3, result) == "历史不足"


def test_bars_are_sorted_deduped_and_truncated():
    bars = [
        _bar("2026-11-24", "3.26", "0.1014"),
        _bar("2026-11-19", "2.69"),
        _bar("2026-11-23", "2.96", "0.1004"),
        _bar("2026-11-23", "2.96", "0.1004"),  # 重复日取后者
        _bar("2026-11-25", "9.99", "0.1000"),  # as_of 之后，忽略
    ]
    result = count_consecutive_limit_up("002122", bars, as_of=date(2026, 11, 24))
    assert result.count == 2


def test_guess_mismatch_cause_upstream_lower():
    bars = [_bar("2026-11-19", "2.69"), _bar("2026-11-23", "2.96", "0.1004")]
    result = count_consecutive_limit_up("002122", bars, as_of=date(2026, 11, 23))
    assert result.count == 1
    assert guess_mismatch_cause(0, result) == "上游偏低"

    # 上游多算：停在普通非涨停日，归到「涨停口径差异」以外的最具体类别
    bars2 = [_bar("2026-11-20", "10.00"), _bar("2026-11-23", "11.50", "0.1500")]
    result2 = count_consecutive_limit_up("600000", bars2, as_of=date(2026, 11, 23))
    assert guess_mismatch_cause(2, result2) == "涨停口径差异"
