"""Role mandate 前置校验：仓位 / 总仓 / 单日亏损 / 单日笔数。

纯函数，**不依赖框架、不依赖 identity 领域**（`backend/CLAUDE.md` §1）。
口径一律以 `docs/risk-control.md` §三 为准，这里只是把它写成代码：

- `equity = account.cash + Σ(position.qty_total × position.last_price)`（`docs/account-ledger.md` §五）
- 单票：`(该股现有市值 + 本单金额) / equity > max_position_pct`
- 总仓：`(Σ持仓市值 + 本单金额) / equity > max_gross_pct`
- 单日亏损：`(day_start_equity - equity) / day_start_equity >= max_daily_loss_pct`（触及即熔断）
- 单日笔数：`orders_today + 1 > max_trades_per_day`

**只拦买入（BUY）**。卖出在降低风险，不该被风控挡住——止损通道必须一直是通的。
越权不是 bug 是特性（`docs/risk-control.md` §三），所以每条违规都带上 mandate 现值与实际值，
让 agent 能看懂「我撞的是哪条线、差多少」。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from uuid import UUID

from app.shared.kernel.trading_rules import Side
from app.trading.domain.models import ZERO, Position, money

RATIO = Decimal("0.000001")

#: 估值缺失（持仓 `last_price <= 0`）时的拒单码：拿不到价就不放行，不拿 0 顶。
CODE_UNPRICED = "risk.mandate.equity_unpriced"
#: equity 非正数（账户被清空/数据坏了）时的拒单码：不做除法。
CODE_EQUITY_INVALID = "risk.mandate.equity_invalid"

CODE_POSITION = "risk.mandate.position"
CODE_GROSS = "risk.mandate.gross"
CODE_DAILY_LOSS = "risk.mandate.daily_loss"
CODE_TRADES = "risk.mandate.trades"


@dataclass(frozen=True, slots=True)
class MandateLimits:
    """mandate 的可校验部分（`identity.domain.models.Mandate` 的镜像）。

    由 api 层从 `identity.agent.mandate` 映射，或由 `Settings` 默认值兜底；
    domain/application 不认识 identity，也就不可能被请求体伪造。
    """

    max_position_pct: Decimal = Decimal("0.20")
    max_gross_pct: Decimal = Decimal("1.00")
    max_daily_loss_pct: Decimal = Decimal("0.03")
    max_trades_per_day: int = 5

    def __post_init__(self) -> None:
        for name in ("max_position_pct", "max_gross_pct", "max_daily_loss_pct"):
            value = getattr(self, name)
            if not (ZERO < value <= 1):
                raise ValueError(f"{name} 必须在 (0, 1] 区间，收到 {value}")
        if self.max_trades_per_day < 0:
            raise ValueError(f"max_trades_per_day 不能为负，收到 {self.max_trades_per_day}")

    def to_payload(self) -> dict[str, str]:
        return {
            "max_position_pct": str(self.max_position_pct),
            "max_gross_pct": str(self.max_gross_pct),
            "max_daily_loss_pct": str(self.max_daily_loss_pct),
            "max_trades_per_day": str(self.max_trades_per_day),
        }


@dataclass(frozen=True, slots=True)
class EquitySnapshot:
    """账户权益快照。`unpriced` 非空表示估值不可信（有持仓但拿不到价）。"""

    equity: Decimal
    market_value: Decimal
    unpriced: tuple[str, ...] = ()

    @property
    def priced(self) -> bool:
        return not self.unpriced

    def to_payload(self) -> dict:
        return {
            "equity": self.equity,
            "market_value": self.market_value,
            "unpriced": list(self.unpriced),
        }


@dataclass(frozen=True, slots=True)
class MandateViolation:
    """一条越权。`detail` 里同时给 mandate 现值与本单后的实际值（文档要求）。"""

    code: str
    message: str
    limit: Decimal
    actual: Decimal
    context: tuple[tuple[str, str], ...] = ()

    def to_detail(self) -> dict[str, str]:
        return {
            "mandate_value": str(self.limit),
            "limit": str(self.limit),
            "actual": str(self.actual),
            **dict(self.context),
        }


def equity_snapshot(cash: Decimal, positions: Sequence[Position]) -> EquitySnapshot:
    """按最后成交价估值。`qty_total<=0` 的持仓跳过；`last_price<=0` 记 gap 不当 0。"""
    market_value = ZERO
    unpriced: list[str] = []
    for position in positions:
        if position.qty_total <= 0:
            continue
        if position.last_price <= 0:
            unpriced.append(position.code)
            continue
        market_value += position.market_value
    market_value = money(market_value)
    return EquitySnapshot(
        equity=money(cash + market_value),
        market_value=market_value,
        unpriced=tuple(unpriced),
    )


def _ratio(numerator: Decimal, denominator: Decimal) -> Decimal:
    """展示用比例：向上取到 6 位，越权值不会显示成「正好等于上限」。"""
    return (numerator / denominator).quantize(RATIO, rounding=ROUND_CEILING)


def _over(numerator: Decimal, denominator: Decimal, limit: Decimal) -> Decimal | None:
    """超限判断用**未量化**的原值，量化只用于展示。

    先把比例 quantize 到 6 位再比较，会把「多 1 分」这类刚越线的单子抹平
    （100000.01/100000 → 1.000000），等于放过越权单。所以这里比原值、报量化值。
    """
    raw = numerator / denominator
    return None if raw <= limit else _ratio(numerator, denominator)


def check_position_limit(
    limits: MandateLimits,
    *,
    code: str,
    order_amount: Decimal,
    positions: Sequence[Position],
    snapshot: EquitySnapshot,
) -> MandateViolation | None:
    held = sum((p.market_value for p in positions if p.code == code and p.qty_total > 0), ZERO)
    actual = _over(held + order_amount, snapshot.equity, limits.max_position_pct)
    if actual is None:
        return None
    return MandateViolation(
        code=CODE_POSITION,
        message=(
            f"单票仓位越权：{code} 本单后 {actual:.2%}，"
            f"mandate 上限 {limits.max_position_pct:.2%}"
        ),
        limit=limits.max_position_pct,
        actual=actual,
        context=(("code", code), ("held_market_value", str(money(held))), ("order_amount", str(order_amount))),
    )


def check_gross_limit(
    limits: MandateLimits,
    *,
    order_amount: Decimal,
    snapshot: EquitySnapshot,
) -> MandateViolation | None:
    actual = _over(snapshot.market_value + order_amount, snapshot.equity, limits.max_gross_pct)
    if actual is None:
        return None
    return MandateViolation(
        code=CODE_GROSS,
        message=(
            f"总仓位越权：本单后 {actual:.2%}，mandate 上限 {limits.max_gross_pct:.2%}"
        ),
        limit=limits.max_gross_pct,
        actual=actual,
        context=(("market_value", str(snapshot.market_value)), ("order_amount", str(order_amount))),
    )


def check_daily_loss_limit(
    limits: MandateLimits,
    *,
    snapshot: EquitySnapshot,
    day_start_equity: Decimal | None,
) -> MandateViolation | None:
    if day_start_equity is None or day_start_equity <= 0:
        return None
    if (day_start_equity - snapshot.equity) / day_start_equity < limits.max_daily_loss_pct:
        return None
    loss = _ratio(day_start_equity - snapshot.equity, day_start_equity)
    return MandateViolation(
        code=CODE_DAILY_LOSS,
        message=(
            f"单日亏损越权：已亏 {loss:.2%}，mandate 上限 {limits.max_daily_loss_pct:.2%}（触及即熔断）"
        ),
        limit=limits.max_daily_loss_pct,
        actual=loss,
        context=(("day_start_equity", str(day_start_equity)), ("equity", str(snapshot.equity))),
    )


def check_trade_count_limit(
    limits: MandateLimits,
    *,
    orders_today: int,
) -> MandateViolation | None:
    next_count = orders_today + 1
    if next_count <= limits.max_trades_per_day:
        return None
    return MandateViolation(
        code=CODE_TRADES,
        message=(
            f"单日笔数越权：今日已入队 {orders_today} 笔，本单是第 {next_count} 笔，"
            f"mandate 上限 {limits.max_trades_per_day} 笔"
        ),
        limit=Decimal(limits.max_trades_per_day),
        actual=Decimal(next_count),
        context=(("orders_today", str(orders_today)), ("next_count", str(next_count))),
    )


def check_mandate(
    limits: MandateLimits,
    *,
    side: Side,
    code: str,
    order_amount: Decimal,
    positions: Sequence[Position],
    snapshot: EquitySnapshot,
    day_start_equity: Decimal | None,
    orders_today: int,
) -> list[MandateViolation]:
    """返回全部越权项（顺序固定 position → gross → daily_loss → trades）。

    调用方取第一条抛异常，拒单码因此稳定；返回列表而不是单条，方便审计/测试看全貌。
    """
    if side is not Side.BUY:
        return []
    violations: list[MandateViolation] = []
    for violation in (
        check_position_limit(limits, code=code, order_amount=order_amount, positions=positions, snapshot=snapshot),
        check_gross_limit(limits, order_amount=order_amount, snapshot=snapshot),
        check_daily_loss_limit(limits, snapshot=snapshot, day_start_equity=day_start_equity),
        check_trade_count_limit(limits, orders_today=orders_today),
    ):
        if violation is not None:
            violations.append(violation)
    return violations


@dataclass(frozen=True, slots=True)
class AgentProfile:
    """`principal → agent` 的最小只读投影（熔断巡检用）。

    trading 不 import identity：由 `trading/infrastructure/identity_adapter.py` 适配，
    测试可注入假实现。`agent_id` 进事件载荷，`limits` 决定该账户的熔断阈值。
    """

    agent_id: UUID
    limits: MandateLimits
