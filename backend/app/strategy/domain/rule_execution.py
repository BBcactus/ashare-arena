"""策略模拟盘执行域口径（item 641 S3，`docs/design/intraday-strategy-execution.md` §5/§6）。

纯业务、零框架依赖：只定义

1. 自动停用原因的分类（§5.7 / §7.3）：把 `place_order` 抛出的拒单码映射到九类
   `AUTO_STOP_REASONS` 之一；不在集合内的拒单码只计入 `rejects_other`，绝不触发停用。
2. 策略持仓的移动平均成本与已实现盈亏口径（§8.4）：买 `(qty×avg_cost + amount + fee)
   / (qty + buy_qty)`，卖 `realized_pnl = amount − fee − sell_qty×avg_cost`；费用计入
   买入成本、卖出从收入扣除，与账户资金模型（`docs/account-ledger.md`）同口径但不改账务。
3. 限频/计数辅助：跨日不清零的 `fire_seq`、幂等键已是 S2 `rule_gate.signal_idempotency_key`。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

ZERO = Decimal("0.00")
_Q4 = Decimal("0.0001")

#: 试验预算拒单码 → 自动停用原因（§5.7）。
_TRIAL_PREFIX = "strategy.trial_budget."
_TRIAL_INACTIVE_CODES = frozenset(
    {
        "paused",
        "exhausted",
        "expired",
        "retired",
        "not_found",
        "deadline_reached",
        "not_active",
    }
)
_TRIAL_MISMATCH_CODES = frozenset(
    {"account_mismatch", "agent_mismatch", "playbook_mismatch", "playbook_version_mismatch"}
)
_TRIAL_REJECTED_CODES = frozenset(
    {
        "daily_loss_limit",
        "cumulative_loss_limit",
        "drawdown_limit",
        "trades_total_limit",
        "trades_per_day_limit",
        "per_trade_limit",
        "position_limit",
        "metrics_unavailable",
    }
)
#: 试验预算守卫未装配/未持久化 → 同 `strategy.guard_unavailable`（fail-closed，§5.7）。
_TRIAL_GUARD_CODES = frozenset({"guard_unavailable", "not_persisted"})

#: 非拒单码的自动停用信号：内部异常 / 守卫不可用（§6.3）。
ORDER_ERROR_CODE = "strategy.internal_error"
CLAIM_UNKNOWN_CODE = "claim_unknown"
GUARD_UNAVAILABLE_CODE = "strategy.guard_unavailable"
#: 测试/调用方可直接使用的停用原因（与 `rule_state.AUTO_STOP_REASONS` 对齐）。
ORDER_ERROR_REASON = "order_error"


def auto_stop_reason_for_reject(code: str | None) -> str | None:
    """把一次下单失败的拒单码映射为自动停用原因；非停用类返回 `None`（§5.7）。"""
    if not code:
        return None
    if code == "role.trading_disabled":
        return "role_trading_disabled"
    if code == GUARD_UNAVAILABLE_CODE:
        return "strategy_guard_unavailable"
    if code.startswith(_TRIAL_PREFIX):
        suffix = code[len(_TRIAL_PREFIX) :]
        if suffix in _TRIAL_INACTIVE_CODES:
            return "trial_budget_inactive"
        if suffix in _TRIAL_MISMATCH_CODES:
            return "trial_budget_mismatch"
        if suffix in _TRIAL_REJECTED_CODES:
            return "trial_budget_rejected"
        if suffix in _TRIAL_GUARD_CODES:
            return "strategy_guard_unavailable"
    # kill_switch / account_switch / feature_disabled / no_quote / quote_stale /
    # ring_unavailable / t1_locked / limit_up / limit_down / risk.held_session_forbidden /
    # risk.autoexec_disabled 等均不触发自动停用。
    return None


def is_autostop_reject(code: str | None) -> bool:
    """是否计入 `rejects_autostop`（§6.4）：可自动停用类 + `order_error` / `claim_unknown` / 守卫不可用。

    其它拒单（`no_quote`、`quote_stale`、`t1_locked`、`limit_up`/`limit_down`、
    `risk.held_session_forbidden`、`risk.autoexec_disabled`、`kill_switch`/`account_switch` 等）
    只计入 `rejects_other`，绝不触发自动停用（§5.7）。
    """
    if not code:
        return False
    if auto_stop_reason_for_reject(code) is not None:
        return True
    return code in {ORDER_ERROR_CODE, CLAIM_UNKNOWN_CODE, GUARD_UNAVAILABLE_CODE}


def _money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _cost(value: Decimal) -> Decimal:
    return value.quantize(_Q4, rounding=ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class StrategyFillResult:
    """一笔归属成交后的策略持仓快照（移动平均成本口径，§8.4）。"""

    qty: int
    avg_cost: Decimal
    realized_pnl: Decimal | None


def apply_fill_to_position(
    *,
    qty: int,
    avg_cost: Decimal,
    side: str,
    fill_qty: int,
    amount: Decimal,
    fee: Decimal,
) -> StrategyFillResult:
    """按移动平均成本口径把一笔成交并入策略持仓（`side` 取 `buy`/`sell`）。

    - 买：`avg_cost = (qty×avg_cost + amount + fee) / (qty + fill_qty)`（买入费用计入成本）。
    - 卖：`realized_pnl = amount − fee − sell_qty×avg_cost`，其中 `sell_qty = min(fill_qty, qty)`
      防止超卖时把不存在的成本基数算成负盈亏（残余仓归零、均价清零）。
    """
    norm_side = (side or "").strip().lower()
    if fill_qty <= 0:
        return StrategyFillResult(qty=qty, avg_cost=_cost(avg_cost), realized_pnl=None)
    if norm_side == "buy":
        new_qty = qty + fill_qty
        total_cost = _cost(avg_cost) * Decimal(qty) + Decimal(amount) + Decimal(fee)
        return StrategyFillResult(
            qty=new_qty,
            avg_cost=_cost(total_cost / Decimal(new_qty)),
            realized_pnl=None,
        )
    cost_qty = min(fill_qty, max(0, qty))
    realized = Decimal(amount) - Decimal(fee) - Decimal(cost_qty) * _cost(avg_cost)
    new_qty = max(0, qty - fill_qty)
    return StrategyFillResult(
        qty=new_qty,
        avg_cost=_cost(avg_cost) if new_qty > 0 else Decimal("0.0000"),
        realized_pnl=_money(realized),
    )


def sellable_attributed_qty(strategy_qty: int, sellable_qty: int) -> int:
    """退出腿可卖数量 = `min(strategy_position.qty, position.sellable_qty)`（§6.2）。"""
    return max(0, min(int(strategy_qty), int(sellable_qty)))


__all__ = [
    "CLAIM_UNKNOWN_CODE",
    "GUARD_UNAVAILABLE_CODE",
    "ORDER_ERROR_CODE",
    "ORDER_ERROR_REASON",
    "StrategyFillResult",
    "apply_fill_to_position",
    "auto_stop_reason_for_reject",
    "is_autostop_reject",
    "sellable_attributed_qty",
]
