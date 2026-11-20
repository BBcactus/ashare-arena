"""mandate 纯函数单测：边界逐条对齐 `docs/risk-control.md` §三。"""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.shared.kernel.trading_rules import Side
from app.trading.domain.mandate import (
    CODE_DAILY_LOSS,
    CODE_GROSS,
    CODE_POSITION,
    CODE_TRADES,
    EquitySnapshot,
    MandateLimits,
    check_daily_loss_limit,
    check_gross_limit,
    check_mandate,
    check_position_limit,
    check_trade_count_limit,
    equity_snapshot,
)
from app.trading.domain.models import Position


def _position(code: str = "600000", *, qty: int = 1000, last: str = "10.00") -> Position:
    return Position(
        account_id=1,
        code=code,
        qty_total=qty,
        qty_available=qty,
        cost_price=Decimal(last),
        last_price=Decimal(last),
    )


# --------------------------------------------------------------------- MandateLimits


def test_limits_defaults_match_docs() -> None:
    limits = MandateLimits()
    assert limits.max_position_pct == Decimal("0.20")
    assert limits.max_gross_pct == Decimal("1.00")
    assert limits.max_daily_loss_pct == Decimal("0.03")
    assert limits.max_trades_per_day == 5


@pytest.mark.parametrize("field", ["max_position_pct", "max_gross_pct", "max_daily_loss_pct"])
@pytest.mark.parametrize("bad", [Decimal(0), Decimal("-0.1"), Decimal("1.5")])
def test_limits_pct_out_of_range(field: str, bad: Decimal) -> None:
    with pytest.raises(ValueError):
        MandateLimits(**{field: bad})


def test_limits_negative_trades_rejected() -> None:
    with pytest.raises(ValueError):
        MandateLimits(max_trades_per_day=-1)


def test_limits_zero_trades_allowed() -> None:
    assert MandateLimits(max_trades_per_day=0).max_trades_per_day == 0


# ------------------------------------------------------------------- equity_snapshot


def test_equity_without_positions() -> None:
    snapshot = equity_snapshot(Decimal("100000.00"), [])
    assert snapshot.equity == Decimal("100000.00")
    assert snapshot.market_value == Decimal("0.00")
    assert snapshot.unpriced == ()
    assert snapshot.priced is True


def test_equity_sums_positions() -> None:
    snapshot = equity_snapshot(
        Decimal("50000.00"),
        [_position("600000", qty=1000, last="10.00"), _position("000001", qty=2000, last="5.50")],
    )
    assert snapshot.market_value == Decimal("21000.00")
    assert snapshot.equity == Decimal("71000.00")


def test_equity_skips_closed_position() -> None:
    snapshot = equity_snapshot(Decimal("1000.00"), [_position("600000", qty=0, last="10.00")])
    assert snapshot.market_value == Decimal("0.00")
    assert snapshot.unpriced == ()


def test_equity_flags_unpriced_position() -> None:
    snapshot = equity_snapshot(Decimal("1000.00"), [_position("600000", qty=100, last="0")])
    assert snapshot.market_value == Decimal("0.00")
    assert snapshot.unpriced == ("600000",)
    assert snapshot.priced is False


# ----------------------------------------------------------------- 单票 / 总仓 / 亏损 / 笔数


def test_position_limit_boundary_is_strict() -> None:
    limits = MandateLimits(max_position_pct=Decimal("0.20"))
    snapshot = EquitySnapshot(equity=Decimal("100000.00"), market_value=Decimal("0.00"))
    # 恰好 20% 通过
    assert check_position_limit(
        limits, code="600000", order_amount=Decimal("20000.00"), positions=[], snapshot=snapshot
    ) is None
    # 多 1 分就拒
    violation = check_position_limit(
        limits, code="600000", order_amount=Decimal("20000.01"), positions=[], snapshot=snapshot
    )
    assert violation is not None
    assert violation.code == CODE_POSITION
    assert violation.limit == Decimal("0.20")
    # 展示值向上取整，越权单不会显示成「正好等于上限」
    assert violation.actual == Decimal("0.200001")


def test_position_limit_counts_existing_holding() -> None:
    limits = MandateLimits(max_position_pct=Decimal("0.20"))
    positions = [_position("600000", qty=1000, last="10.00")]  # 市值 10000
    snapshot = equity_snapshot(Decimal("90000.00"), positions)  # equity 100000
    violation = check_position_limit(
        limits, code="600000", order_amount=Decimal("10500.00"), positions=positions, snapshot=snapshot
    )
    assert violation is not None
    assert violation.code == CODE_POSITION
    assert dict(violation.context)["held_market_value"] == "10000.00"


def test_position_limit_ignores_other_codes() -> None:
    limits = MandateLimits(max_position_pct=Decimal("0.20"))
    positions = [_position("000001", qty=1000, last="10.00")]
    snapshot = equity_snapshot(Decimal("90000.00"), positions)
    assert check_position_limit(
        limits, code="600000", order_amount=Decimal("20000.00"), positions=positions, snapshot=snapshot
    ) is None


def test_gross_limit_boundary() -> None:
    limits = MandateLimits(max_gross_pct=Decimal("1.00"))
    snapshot = EquitySnapshot(equity=Decimal("100000.00"), market_value=Decimal("0.00"))
    assert check_gross_limit(limits, order_amount=Decimal("100000.00"), snapshot=snapshot) is None
    violation = check_gross_limit(limits, order_amount=Decimal("100000.01"), snapshot=snapshot)
    assert violation is not None
    assert violation.code == CODE_GROSS


def test_gross_limit_with_existing_positions() -> None:
    limits = MandateLimits(max_gross_pct=Decimal("1.00"))
    positions = [_position("600000", qty=9500, last="10.00")]  # 95000
    snapshot = equity_snapshot(Decimal("5000.00"), positions)  # equity 100000
    violation = check_gross_limit(limits, order_amount=Decimal("10000.00"), snapshot=snapshot)
    assert violation is not None
    assert violation.code == CODE_GROSS
    assert violation.actual == Decimal("1.050000")


def test_daily_loss_boundary_is_inclusive() -> None:
    limits = MandateLimits(max_daily_loss_pct=Decimal("0.03"))
    base = Decimal("100000.00")
    # 亏 2.9% 通过
    assert check_daily_loss_limit(
        limits, snapshot=EquitySnapshot(equity=Decimal("97100.00"), market_value=Decimal("0.00")), day_start_equity=base
    ) is None
    # 恰好 3% 就熔断
    violation = check_daily_loss_limit(
        limits, snapshot=EquitySnapshot(equity=Decimal("97000.00"), market_value=Decimal("0.00")), day_start_equity=base
    )
    assert violation is not None
    assert violation.code == CODE_DAILY_LOSS
    assert violation.actual == Decimal("0.030000")


def test_daily_loss_profit_passes() -> None:
    limits = MandateLimits()
    assert check_daily_loss_limit(
        limits, snapshot=EquitySnapshot(equity=Decimal("105000.00"), market_value=Decimal("0.00")), day_start_equity=Decimal("100000.00")
    ) is None


def test_daily_loss_without_baseline_passes() -> None:
    limits = MandateLimits()
    assert check_daily_loss_limit(
        limits, snapshot=EquitySnapshot(equity=Decimal("1.00"), market_value=Decimal("0.00")), day_start_equity=None
    ) is None


def test_trade_count_boundary() -> None:
    limits = MandateLimits(max_trades_per_day=5)
    assert check_trade_count_limit(limits, orders_today=4) is None  # 第 5 笔
    violation = check_trade_count_limit(limits, orders_today=5)  # 第 6 笔
    assert violation is not None
    assert violation.code == CODE_TRADES
    assert violation.limit == Decimal(5)
    assert violation.actual == Decimal(6)


def test_violation_detail_is_all_strings() -> None:
    limits = MandateLimits(max_trades_per_day=0)
    violation = check_trade_count_limit(limits, orders_today=0)
    assert violation is not None
    detail = violation.to_detail()
    assert all(isinstance(value, str) for value in detail.values())
    assert detail["mandate_value"] == "0"
    assert detail["actual"] == "1"


# --------------------------------------------------------------------- check_mandate


def _snapshot(**kwargs) -> EquitySnapshot:
    defaults = {"equity": Decimal("100000.00"), "market_value": Decimal("0.00")}
    return EquitySnapshot(**{**defaults, **kwargs})


def test_sell_is_never_blocked() -> None:
    violations = check_mandate(
        MandateLimits(max_position_pct=Decimal("0.01"), max_gross_pct=Decimal("0.01"), max_daily_loss_pct=Decimal("0.01"), max_trades_per_day=0),
        side=Side.SELL,
        code="600000",
        order_amount=Decimal("50000.00"),
        positions=[],
        snapshot=_snapshot(equity=Decimal("1000.00")),
        day_start_equity=Decimal("100000.00"),
        orders_today=99,
    )
    assert violations == []


def test_check_mandate_order_and_multiple_violations() -> None:
    limits = MandateLimits(max_position_pct=Decimal("0.05"), max_gross_pct=Decimal("0.10"))
    violations = check_mandate(
        limits,
        side=Side.BUY,
        code="600000",
        order_amount=Decimal("50000.00"),
        positions=[],
        snapshot=_snapshot(),
        day_start_equity=None,
        orders_today=0,
    )
    assert [v.code for v in violations] == [CODE_POSITION, CODE_GROSS]


def test_check_mandate_clean_order() -> None:
    violations = check_mandate(
        MandateLimits(),
        side=Side.BUY,
        code="600000",
        order_amount=Decimal("10000.00"),
        positions=[],
        snapshot=_snapshot(),
        day_start_equity=Decimal("100000.00"),
        orders_today=0,
    )
    assert violations == []
