"""item 641 S3：策略意图/执行域口径单测（手数、限价、仓位、保护、拒单分类、成本口径）。"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.shared.kernel.trading_rules import Side
from app.strategy.domain.rule_execution import (
    CLAIM_UNKNOWN_CODE,
    GUARD_UNAVAILABLE_CODE,
    ORDER_ERROR_CODE,
    StrategyFillResult,
    apply_fill_to_position,
    auto_stop_reason_for_reject,
    is_autostop_reject,
    sellable_attributed_qty,
)
from app.strategy.domain.rule_intent import (
    align_lot,
    plan_buy_qty,
    plan_sell_qty,
    resolve_limit_price,
    to_protect,
)


def test_align_lot_main_board_100_step() -> None:
    assert align_lot("600000", 50) == 0
    assert align_lot("600000", 100) == 100
    assert align_lot("600000", 199) == 100
    assert align_lot("600000", 1234) == 1200


def test_align_lot_star_market_200_start_1_step() -> None:
    assert align_lot("688001", 199) == 0
    assert align_lot("688001", 200) == 200
    assert align_lot("688001", 250) == 250
    assert align_lot("688001", 320) == 320


def test_align_lot_zero_or_negative() -> None:
    assert align_lot("600000", 0) == 0
    assert align_lot("600000", -100) == 0


def test_resolve_limit_price_buy_and_sell_with_band_clamp() -> None:
    buy = resolve_limit_price(Side.BUY, Decimal("10.00"), Decimal(20), Decimal("11.00"), Decimal("9.00"))
    assert buy == Decimal("10.02")
    sell = resolve_limit_price(Side.SELL, Decimal("10.00"), Decimal(20), Decimal("11.00"), Decimal("9.00"))
    assert sell == Decimal("9.98")
    # 超过涨停/跌停夹回
    assert resolve_limit_price(Side.BUY, Decimal("11.00"), Decimal(500), Decimal("11.00"), Decimal("9.00")) == Decimal("11.00")
    assert resolve_limit_price(Side.SELL, Decimal("9.00"), Decimal(500), Decimal("11.00"), Decimal("9.00")) == Decimal("9.00")


def test_plan_buy_qty_by_equity_pct_and_cash() -> None:
    # 权益 100000 × 10% = 10000；价格 10 元 → 1000 股
    qty = plan_buy_qty(Decimal(100000), Decimal("10.00"), Decimal(10), "600000", Decimal(100000))
    assert qty == 1000
    # 可用现金只够 500 股（含费用后不够 600 股）
    qty_cash = plan_buy_qty(Decimal(100000), Decimal("10.00"), Decimal(100), "600000", Decimal(5010))
    assert qty_cash == 500
    # 权益缺失→0
    assert plan_buy_qty(None, Decimal("10.00"), Decimal(10), "600000", Decimal(100000)) == 0
    # 不够一手→0
    assert plan_buy_qty(Decimal(100), Decimal("10.00"), Decimal(10), "600000", Decimal(100000)) == 0


def test_plan_sell_qty_and_sellable() -> None:
    assert plan_sell_qty(500, 300) == 300
    assert plan_sell_qty(200, 500) == 200
    assert plan_sell_qty(0, 500) == 0
    assert sellable_attributed_qty(500, 300) == 300
    assert sellable_attributed_qty(300, 500) == 300
    assert sellable_attributed_qty(5, -1) == 0


def test_to_protect_sign_conversion() -> None:
    assert to_protect({"stop_loss_pct": Decimal(5), "take_profit_pct": Decimal(10)}, 500) == {
        "stop_loss_pct": "-5",
        "take_profit_pct": "10",
        "qty": 500,
    }
    assert to_protect({"stop_loss_pct": "2.5"}, 100) == {"stop_loss_pct": "-2.5", "qty": 100}
    assert to_protect(None, 100) is None
    assert to_protect({"stop_loss_pct": "5"}, 0) is None


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("strategy.trial_budget.paused", "trial_budget_inactive"),
        ("strategy.trial_budget.exhausted", "trial_budget_inactive"),
        ("strategy.trial_budget.expired", "trial_budget_inactive"),
        ("strategy.trial_budget.retired", "trial_budget_inactive"),
        ("strategy.trial_budget.not_found", "trial_budget_inactive"),
        ("strategy.trial_budget.deadline_reached", "trial_budget_inactive"),
        ("strategy.trial_budget.not_active", "trial_budget_inactive"),
        ("strategy.trial_budget.account_mismatch", "trial_budget_mismatch"),
        ("strategy.trial_budget.agent_mismatch", "trial_budget_mismatch"),
        ("strategy.trial_budget.playbook_mismatch", "trial_budget_mismatch"),
        ("strategy.trial_budget.playbook_version_mismatch", "trial_budget_mismatch"),
        ("strategy.trial_budget.daily_loss_limit", "trial_budget_rejected"),
        ("strategy.trial_budget.cumulative_loss_limit", "trial_budget_rejected"),
        ("strategy.trial_budget.drawdown_limit", "trial_budget_rejected"),
        ("strategy.trial_budget.trades_total_limit", "trial_budget_rejected"),
        ("strategy.trial_budget.trades_per_day_limit", "trial_budget_rejected"),
        ("strategy.trial_budget.per_trade_limit", "trial_budget_rejected"),
        ("strategy.trial_budget.position_limit", "trial_budget_rejected"),
        ("strategy.trial_budget.metrics_unavailable", "trial_budget_rejected"),
        ("role.trading_disabled", "role_trading_disabled"),
        ("strategy.guard_unavailable", "strategy_guard_unavailable"),
        ("strategy.trial_budget.guard_unavailable", "strategy_guard_unavailable"),
        ("strategy.trial_budget.not_persisted", "strategy_guard_unavailable"),
    ],
)
def test_auto_stop_reason_mapping(code: str, expected: str) -> None:
    assert auto_stop_reason_for_reject(code) == expected
    assert is_autostop_reject(code) is True


@pytest.mark.parametrize(
    "code",
    [
        None,
        "",
        "kill_switch.frozen",
        "strategy.account_switch_enabled",
        "strategy.feature_disabled",
        "quote.missing",
        "quote.stale",
        "risk.t1_locked",
        "risk.limit_up",
        "risk.limit_down",
        "risk.held_session_forbidden",
        "risk.autoexec_disabled",
        "risk.insufficient_cash",
        "strategy.version_inactive",
    ],
)
def test_no_auto_stop_codes(code: str | None) -> None:
    assert auto_stop_reason_for_reject(code) is None
    assert is_autostop_reject(code) is False


def test_internal_codes_count_as_autostop_but_no_reason() -> None:
    for code in (ORDER_ERROR_CODE, CLAIM_UNKNOWN_CODE, GUARD_UNAVAILABLE_CODE):
        assert is_autostop_reject(code) is True


def test_apply_fill_buy_moving_average_includes_fee() -> None:
    # 原有 100 股 @ 10.0000；再买 200 股成交 2000，费用 5
    result = apply_fill_to_position(
        qty=100,
        avg_cost=Decimal("10.0000"),
        side="buy",
        fill_qty=200,
        amount=Decimal("2000.00"),
        fee=Decimal("5.00"),
    )
    assert result == StrategyFillResult(
        qty=300,
        avg_cost=Decimal("10.0167"),
        realized_pnl=None,
    )


def test_apply_fill_sell_realized_pnl_and_partial() -> None:
    result = apply_fill_to_position(
        qty=300,
        avg_cost=Decimal("10.0000"),
        side="sell",
        fill_qty=100,
        amount=Decimal("1100.00"),
        fee=Decimal("1.61"),
    )
    assert result.qty == 200
    assert result.avg_cost == Decimal("10.0000")
    assert result.realized_pnl == Decimal("98.39")


def test_apply_fill_sell_clears_position_and_caps_cost_qty() -> None:
    result = apply_fill_to_position(
        qty=100,
        avg_cost=Decimal("10.0000"),
        side="sell",
        fill_qty=150,
        amount=Decimal("1500.00"),
        fee=Decimal("0.77"),
    )
    assert result.qty == 0
    assert result.avg_cost == Decimal("0.0000")
    # realized 只按存在的 100 股算成本
    assert result.realized_pnl == Decimal("499.23")


def test_apply_fill_zero_qty_is_noop() -> None:
    result = apply_fill_to_position(
        qty=100,
        avg_cost=Decimal("10.0000"),
        side="buy",
        fill_qty=0,
        amount=Decimal(0),
        fee=Decimal(0),
    )
    assert result == StrategyFillResult(qty=100, avg_cost=Decimal("10.0000"), realized_pnl=None)
