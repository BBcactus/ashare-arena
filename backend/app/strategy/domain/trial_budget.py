"""策略试验预算（纯领域）：小额试错、亏损有界、赢了再放大。

口径见 `docs/trial-budget.md`：

- 预算挂在 **现有模拟账户 + 打法版本** 上，只是一组上限与状态机；**不是资金池**，
  不参与本金分配/冻结/账本。资金与成交仍完全由 `capital_account` / `oms_*` 决定。
- 亏损/回撤/次数全部从**不可变成交流水**读取重算（不维护可变计数器），因此部分成交、
  手续费、撤单、重复事件、重启与重放都不会重复扣预算。
- 触发上限只**停用这笔试验**（→ `exhausted` / `expired`），不冻结账户、不影响其它打法。
- 缺数据（行情缺失导致持仓市值/回撤不可知）显式进 `gaps`，开销类校验 fail-closed，
  不把未知当 0。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from app.shared.kernel.errors import InvalidArgument
from app.strategy.domain.journal import clean_text, validate_code
from app.strategy.domain.models import validate_playbook_key

BUDGET_STATUSES: tuple[str, ...] = (
    "active",
    "paused",
    "exhausted",
    "expired",
    "retired",
)
#: 终态：任何迁移不得把它们改回 active（只能由用户/agent 另建一笔新试验）。
TERMINAL_STATUSES: frozenset[str] = frozenset({"exhausted", "expired", "retired"})
#: 允许 `update` 调整的配置状态（终态只可读/归档，不再复活）。
EDITABLE_STATUSES: frozenset[str] = frozenset({"active", "paused"})
EVENT_TYPES: tuple[str, ...] = (
    "created",
    "updated",
    "paused",
    "resumed",
    "retired",
    "exhausted",
    "expired",
)
MAX_NAME_LENGTH = 80
MAX_REASON_LENGTH = 500
MAX_IDEMPOTENCY_LENGTH = 80
CENT = Decimal("0.01")
RATIO4 = Decimal("0.0001")


def _dec(value: Decimal | float | str) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:  # pragma: no cover - 防御
        raise InvalidArgument("数值格式不合法", code="strategy.trial_budget.invalid_number") from exc


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _ratio(value: Decimal) -> Decimal:
    return value.quantize(RATIO4, rounding=ROUND_HALF_UP)


def _f(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, int | float):
        return float(value)
    return None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


@dataclass(frozen=True, slots=True)
class TrialBudget:
    """一笔试验预算（金额单位元，比例为 0–1 小数）。"""

    id: int | None
    account_id: Any
    agent_id: Any
    user_id: Any
    playbook_key: str
    playbook_version: int | None
    name: str
    status: str
    baseline_equity: Decimal
    baseline_as_of: datetime
    max_loss_per_trade: Decimal | None = None
    max_daily_loss: Decimal | None = None
    max_cumulative_loss: Decimal | None = None
    max_drawdown_pct: Decimal | None = None
    max_position_pct: Decimal | None = None
    max_trades_total: int | None = None
    max_trades_per_day: int | None = None
    deadline_at: datetime | None = None
    status_reason: str | None = None
    trigger_evidence: dict[str, Any] = field(default_factory=dict)
    status_changed_at: datetime | None = None
    idempotency_key: str | None = None
    created_by_type: str = "agent"
    created_by_id: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "account_id": str(self.account_id),
            "agent_id": str(self.agent_id),
            "user_id": str(self.user_id) if self.user_id is not None else None,
            "playbook_key": self.playbook_key,
            "playbook_version": self.playbook_version,
            "name": self.name,
            "status": self.status,
            "is_active": self.status == "active",
            "baseline_equity": float(self.baseline_equity),
            "baseline_as_of": _iso(self.baseline_as_of),
            "max_loss_per_trade": _f(self.max_loss_per_trade),
            "max_daily_loss": _f(self.max_daily_loss),
            "max_cumulative_loss": _f(self.max_cumulative_loss),
            "max_drawdown_pct": _f(self.max_drawdown_pct),
            "max_position_pct": _f(self.max_position_pct),
            "max_trades_total": self.max_trades_total,
            "max_trades_per_day": self.max_trades_per_day,
            "deadline_at": _iso(self.deadline_at),
            "status_reason": self.status_reason,
            "trigger_evidence": dict(self.trigger_evidence or {}),
            "status_changed_at": _iso(self.status_changed_at),
            "idempotency_key": self.idempotency_key,
            "created_by_type": self.created_by_type,
            "created_by_id": self.created_by_id,
            "created_at": _iso(self.created_at),
            "updated_at": _iso(self.updated_at),
        }


# ---------------------------------------------------------------------------
# 输入校验（领域纯函数，API / MCP / 服务共用）
# ---------------------------------------------------------------------------


def _positive_money(value: Any, *, field_name: str) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise InvalidArgument(f"{field_name} 必须是正数", code="strategy.trial_budget.invalid_limit")
    amount = money_value(value)
    if amount <= 0:
        raise InvalidArgument(
            f"{field_name} 必须大于 0", code="strategy.trial_budget.invalid_limit"
        )
    return amount


def money_value(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal | int | float | str):
        raise InvalidArgument("金额必须是数值", code="strategy.trial_budget.invalid_limit")
    amount = _money(_dec(value))
    if amount < 0:
        raise InvalidArgument(
            "金额不能为负", code="strategy.trial_budget.invalid_limit"
        )
    return amount


def _ratio_value(value: Any, *, field_name: str, allow_one: bool) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, Decimal | int | float | str):
        raise InvalidArgument(
            f"{field_name} 必须是 0–1 小数（如 0.05 表示 5%）",
            code="strategy.trial_budget.invalid_ratio",
        )
    ratio = _ratio(_dec(value))
    if ratio <= 0 or ratio > Decimal(1):
        raise InvalidArgument(
            f"{field_name} 必须大于 0 且不超过 1（如 0.05=5%）",
            code="strategy.trial_budget.invalid_ratio",
            detail={"field": field_name, "value": str(value)},
        )
    return ratio


def _positive_int(value: Any, *, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidArgument(
            f"{field_name} 必须是 1 以上的整数", code="strategy.trial_budget.invalid_count"
        )
    if value < 1:
        raise InvalidArgument(
            f"{field_name} 必须 ≥ 1", code="strategy.trial_budget.invalid_count"
        )
    return value


def validate_budget_fields(
    *,
    playbook_key: Any,
    playbook_version: Any,
    name: Any,
    max_loss_per_trade: Any = None,
    max_daily_loss: Any = None,
    max_cumulative_loss: Any = None,
    max_drawdown_pct: Any = None,
    max_position_pct: Any = None,
    max_trades_total: Any = None,
    max_trades_per_day: Any = None,
    deadline_at: Any = None,
    now: datetime,
) -> dict[str, Any]:
    """校验并归一预算配置；至少要有 1 条上限（无上限的「试验」没有意义）。"""
    key = validate_playbook_key(playbook_key)
    version: int | None
    if playbook_version is None:
        version = None
    elif isinstance(playbook_version, bool) or not isinstance(playbook_version, int):
        raise InvalidArgument(
            "playbook_version 必须是整数", code="strategy.trial_budget.invalid_version"
        )
    elif playbook_version < 1:
        raise InvalidArgument(
            "playbook_version 必须 ≥ 1", code="strategy.trial_budget.invalid_version"
        )
    else:
        version = playbook_version
    cleaned_name = clean_text(
        name, field_name="name", max_len=MAX_NAME_LENGTH, required=True
    )
    limits = {
        "max_loss_per_trade": _positive_money(
            max_loss_per_trade, field_name="max_loss_per_trade"
        ),
        "max_daily_loss": _positive_money(max_daily_loss, field_name="max_daily_loss"),
        "max_cumulative_loss": _positive_money(
            max_cumulative_loss, field_name="max_cumulative_loss"
        ),
        "max_drawdown_pct": _ratio_value(
            max_drawdown_pct, field_name="max_drawdown_pct", allow_one=True
        ),
        "max_position_pct": _ratio_value(
            max_position_pct, field_name="max_position_pct", allow_one=True
        ),
        "max_trades_total": _positive_int(
            max_trades_total, field_name="max_trades_total"
        ),
        "max_trades_per_day": _positive_int(
            max_trades_per_day, field_name="max_trades_per_day"
        ),
    }
    if all(value is None for value in limits.values()):
        raise InvalidArgument(
            "至少设置一条试验上限（金额/回撤/仓位/次数/期限之一）",
            code="strategy.trial_budget.no_limits",
        )
    deadline: datetime | None = None
    if deadline_at is not None:
        if isinstance(deadline_at, str):
            try:
                deadline = datetime.fromisoformat(deadline_at)
            except ValueError as exc:
                raise InvalidArgument(
                    "deadline_at 需要 ISO-8601 时间", code="strategy.trial_budget.invalid_deadline"
                ) from exc
        elif isinstance(deadline_at, datetime):
            deadline = deadline_at
        else:
            raise InvalidArgument(
                "deadline_at 需要 ISO-8601 时间", code="strategy.trial_budget.invalid_deadline"
            )
        if deadline.tzinfo is None:
            raise InvalidArgument(
                "deadline_at 必须带时区（如 +08:00 / Z）",
                code="strategy.trial_budget.invalid_deadline",
            )
        if deadline <= now:
            raise InvalidArgument(
                "试验期限必须晚于当前时间", code="strategy.trial_budget.invalid_deadline"
            )
    return {
        "playbook_key": key,
        "playbook_version": version,
        "name": cleaned_name,
        "deadline_at": deadline,
        **limits,
    }


class _UnsetType:
    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return "<UNSET>"


_UNSET = _UnsetType()
#: 供 API/应用层区分「未传字段」与显式 null。
UNSET = _UNSET


def validate_update_fields(
    *,
    name: Any = UNSET,
    max_loss_per_trade: Any = UNSET,
    max_daily_loss: Any = UNSET,
    max_cumulative_loss: Any = UNSET,
    max_drawdown_pct: Any = UNSET,
    max_position_pct: Any = UNSET,
    max_trades_total: Any = UNSET,
    max_trades_per_day: Any = UNSET,
    deadline_at: Any = UNSET,
    playbook_version: Any = UNSET,
    now: datetime,
) -> dict[str, Any]:
    """部分更新：只返回显式传入的字段（None 表示清空该上限；不传用 UNSET）。"""
    updates: dict[str, Any] = {}
    if name is not UNSET:
        updates["name"] = clean_text(
            name, field_name="name", max_len=MAX_NAME_LENGTH, required=True
        )
    for field_name, value in (
        ("max_loss_per_trade", max_loss_per_trade),
        ("max_daily_loss", max_daily_loss),
        ("max_cumulative_loss", max_cumulative_loss),
        ("max_drawdown_pct", max_drawdown_pct),
        ("max_position_pct", max_position_pct),
        ("max_trades_total", max_trades_total),
        ("max_trades_per_day", max_trades_per_day),
    ):
        if value is UNSET:
            continue
        if field_name in ("max_loss_per_trade", "max_daily_loss", "max_cumulative_loss"):
            updates[field_name] = _positive_money(value, field_name=field_name)
        elif field_name in ("max_drawdown_pct", "max_position_pct"):
            updates[field_name] = _ratio_value(value, field_name=field_name, allow_one=True)
        else:
            updates[field_name] = _positive_int(value, field_name=field_name)
    if deadline_at is not UNSET:
        if deadline_at is None:
            updates["deadline_at"] = None
        else:
            deadline = deadline_at
            if isinstance(deadline, str):
                try:
                    deadline = datetime.fromisoformat(deadline)
                except ValueError as exc:
                    raise InvalidArgument(
                        "deadline_at 需要 ISO-8601 时间",
                        code="strategy.trial_budget.invalid_deadline",
                    ) from exc
            if not isinstance(deadline, datetime) or deadline.tzinfo is None:
                raise InvalidArgument(
                    "deadline_at 必须带时区", code="strategy.trial_budget.invalid_deadline"
                )
            if deadline <= now:
                raise InvalidArgument(
                    "试验期限必须晚于当前时间",
                    code="strategy.trial_budget.invalid_deadline",
                )
            updates["deadline_at"] = deadline
    if playbook_version is not UNSET:
        if playbook_version is None:
            updates["playbook_version"] = None
        elif isinstance(playbook_version, bool) or not isinstance(playbook_version, int):
            raise InvalidArgument(
                "playbook_version 必须是整数", code="strategy.trial_budget.invalid_version"
            )
        elif playbook_version < 1:
            raise InvalidArgument(
                "playbook_version 必须 ≥ 1", code="strategy.trial_budget.invalid_version"
            )
        else:
            updates["playbook_version"] = playbook_version
    return updates


# ---------------------------------------------------------------------------
# 指标聚合（从不可变成交流水重算）
# ---------------------------------------------------------------------------


def compute_budget_metrics(
    trades: Sequence[Mapping[str, Any]],
    *,
    budget: TrialBudget,
    today: date,
    now: datetime,
    marks: Mapping[str, float | Decimal | None] | None = None,
    position_costs: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """从试验成交序列（按时间升序）计算亏损/回撤/次数/仓位指标。

    `trades` 每项：`side, code, price, qty, amount, fee, realized_pnl, traded_at`。
    只读聚合，不写库；任何缺价显式进 `gaps`，对应指标为 `None`。
    """
    marks = marks or {}
    gaps: list[str] = []
    ordered = sorted(
        trades,
        key=lambda t: (
            t.get("traded_at") or datetime.min,
            t.get("id") or 0,
        ),
    )
    fees_total = Decimal(0)
    realized_total = Decimal(0)
    realized_today = Decimal(0)
    trades_today = 0
    order_ids: set[Any] = set()
    open_qty: dict[str, int] = {}
    cost_basis: dict[str, Decimal] = {}
    sell_pnls: list[Decimal] = []
    peak = budget.baseline_equity
    worst_drawdown_amount = Decimal(0)
    for trade in ordered:
        amount = _dec(trade.get("amount") or 0)
        fee = _dec(trade.get("fee") or 0)
        pnl = _dec(trade.get("realized_pnl") or 0)
        fees_total += fee
        realized_total += pnl
        traded_at = trade.get("traded_at")
        if isinstance(traded_at, datetime) and traded_at.date() == today:
            trades_today += 1
            realized_today += pnl
        if trade.get("order_id") is not None:
            order_ids.add(trade.get("order_id"))
        code = str(trade.get("code") or "")
        side = str(trade.get("side") or "").lower()
        qty = int(trade.get("qty") or 0)
        if side == "buy":
            open_qty[code] = open_qty.get(code, 0) + qty
            cost_basis[code] = cost_basis.get(code, Decimal(0)) + amount + fee
        elif side == "sell":
            sell_pnls.append(pnl)
            prev_qty = open_qty.get(code, 0)
            remaining = max(0, prev_qty - qty)
            if remaining == 0:
                open_qty.pop(code, None)
                cost_basis.pop(code, None)
            else:
                open_qty[code] = remaining
        # 已实现权益曲线（基线 + 累计已实现盈亏）用于回撤
        equity_now = budget.baseline_equity + realized_total
        peak = max(peak, equity_now)
        if peak > peak.__class__(0):
            dd = peak - equity_now
            worst_drawdown_amount = max(worst_drawdown_amount, dd)
    current_realized_equity = budget.baseline_equity + realized_total

    # 未平仓归属（试验自身买卖净额）按最新可得收盘标记
    open_positions: list[dict[str, Any]] = []
    exposure = Decimal(0)
    exposure_gap = False
    for code, qty in sorted(open_qty.items()):
        mark = marks.get(code)
        mark_value: Decimal | None = None
        if mark is not None:
            mark_value = _dec(mark)
        position_row = (position_costs or {}).get(code) or {}
        last_price = position_row.get("last_price")
        entry_price = (
            cost_basis[code] / Decimal(qty) if qty > 0 and code in cost_basis else None
        )
        if mark_value is not None and mark_value > 0:
            market_value = _money(mark_value * qty)
            exposure += market_value
        else:
            market_value = None
            exposure_gap = True
        open_positions.append(
            {
                "code": code,
                "qty": qty,
                "cost_basis": float(_money(cost_basis.get(code, Decimal(0)))),
                "avg_cost": float(_money(entry_price)) if entry_price is not None else None,
                "mark_price": float(mark_value) if mark_value is not None else None,
                "market_value": float(market_value) if market_value is not None else None,
                "last_price": _f(last_price),
                "price_status": "ok" if market_value is not None else "gap",
            }
        )
    if exposure_gap:
        gaps.append("open_position_mark_missing")
    equity_estimate: Decimal | None = None
    drawdown_amount: Decimal | None
    if not exposure_gap:
        equity_estimate = _money(current_realized_equity + exposure)
        peak = max(peak, equity_estimate)
        drawdown_amount = max(Decimal(0), peak - equity_estimate)
    else:
        drawdown_amount = worst_drawdown_amount if worst_drawdown_amount > 0 else None
    if budget.baseline_equity > 0:
        drawdown_pct: float | None = (
            round(float(drawdown_amount / budget.baseline_equity), 6)
            if drawdown_amount is not None
            else None
        )
    else:
        drawdown_pct = None
        gaps.append("baseline_equity_zero")
    exposure_pct: float | None = (
        round(float(exposure / budget.baseline_equity), 6)
        if not exposure_gap and budget.baseline_equity > 0
        else None
    )
    daily_loss = max(Decimal(0), -realized_today)
    cumulative_loss = max(Decimal(0), -realized_total)
    closed = len(sell_pnls)
    wins = [p for p in sell_pnls if p > 0]
    losses = [p for p in sell_pnls if p < 0]
    gross_profit = sum(wins, Decimal(0))
    gross_loss = -sum(losses, Decimal(0))
    decided = len(wins) + len(losses)
    win_rate = round(len(wins) / decided, 4) if decided else None
    profit_factor = (
        round(float(gross_profit / gross_loss), 4) if gross_loss > 0 else None
    )
    avg_win = float(_money(gross_profit / len(wins))) if wins else None
    avg_loss = float(_money(gross_loss / len(losses))) if losses else None
    expectancy_amount = _money(realized_total / closed) if closed else None
    expectancy_pct = (
        round(float(expectancy_amount / budget.baseline_equity * 100), 4)
        if expectancy_amount is not None and budget.baseline_equity > 0
        else None
    )
    return {
        "as_of": now.isoformat(),
        "baseline_equity": float(budget.baseline_equity),
        "trade_count": len(ordered),
        "order_count": len(order_ids),
        "trades_today": trades_today,
        "buy_count": sum(1 for t in ordered if str(t.get("side")).lower() == "buy"),
        "sell_count": sum(1 for t in ordered if str(t.get("side")).lower() == "sell"),
        "fees_total": float(_money(fees_total)),
        "realized_pnl": float(_money(realized_total)),
        "realized_pnl_today": float(_money(realized_today)),
        "daily_loss": float(_money(daily_loss)),
        "cumulative_loss": float(_money(cumulative_loss)),
        "closed_trades": closed,
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "win_rate": win_rate,
        "gross_profit": float(_money(gross_profit)),
        "gross_loss": float(_money(gross_loss)),
        "profit_factor": profit_factor,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "expectancy_amount": float(expectancy_amount) if expectancy_amount is not None else None,
        "expectancy_pct": expectancy_pct,
        "realized_return_pct": (
            round(float(realized_total / budget.baseline_equity * 100), 4)
            if budget.baseline_equity > 0
            else None
        ),
        "realized_equity": float(_money(current_realized_equity)),
        "open_exposure": None if exposure_gap else float(_money(exposure)),
        "open_exposure_pct": exposure_pct,
        "open_positions": open_positions,
        "equity_estimate": float(equity_estimate) if equity_estimate is not None else None,
        "drawdown_amount": float(_money(drawdown_amount)) if drawdown_amount is not None else None,
        "drawdown_pct": drawdown_pct,
        "gaps": gaps,
    }


def check_limits(
    budget: TrialBudget,
    metrics: Mapping[str, Any],
    *,
    now: datetime,
) -> dict[str, Any]:
    """判定这笔试验是否已达**自动停用**上限（exhausted/expired），按固定优先级。

    只针对当前 `active` 预算调用；返回：
    `{"hit": bool, "to_status": "exhausted"|"expired"|None, "reason_code": str|None,
      "reason": str|None, "evidence": {...}}`
    """
    if budget.status != "active":
        return {"hit": False, "to_status": None, "reason_code": None, "reason": None, "evidence": {}}
    if budget.deadline_at is not None and now >= budget.deadline_at:
        return {
            "hit": True,
            "to_status": "expired",
            "reason_code": "deadline_reached",
            "reason": f"试验期限已到（{budget.deadline_at.isoformat()}）",
            "evidence": {
                "limit": "deadline_at",
                "deadline_at": budget.deadline_at.isoformat(),
                "as_of": now.isoformat(),
                "metrics": _evidence_subset(metrics),
            },
        }
    daily_loss = _dec(metrics.get("daily_loss") or 0)
    if budget.max_daily_loss is not None and daily_loss >= budget.max_daily_loss:
        return _exhausted(
            "daily_loss_limit",
            budget.max_daily_loss,
            daily_loss,
            metrics,
            now,
            "当日累计已实现亏损达到单日上限",
        )
    cumulative_loss = _dec(metrics.get("cumulative_loss") or 0)
    if (
        budget.max_cumulative_loss is not None
        and cumulative_loss >= budget.max_cumulative_loss
    ):
        return _exhausted(
            "cumulative_loss_limit",
            budget.max_cumulative_loss,
            cumulative_loss,
            metrics,
            now,
            "试验累计已实现亏损达到累计上限",
        )
    dd_pct = metrics.get("drawdown_pct")
    if (
        budget.max_drawdown_pct is not None
        and dd_pct is not None
        and _dec(dd_pct) >= budget.max_drawdown_pct
    ):
        return _exhausted(
            "drawdown_limit",
            budget.max_drawdown_pct,
            _dec(dd_pct),
            metrics,
            now,
            "试验回撤达到上限",
        )
    trades_total = int(metrics.get("trade_count") or 0)
    if budget.max_trades_total is not None and trades_total >= budget.max_trades_total:
        return _exhausted(
            "trades_total_limit",
            Decimal(budget.max_trades_total),
            Decimal(trades_total),
            metrics,
            now,
            "成交次数达到试验总次数上限",
        )
    trades_today = int(metrics.get("trades_today") or 0)
    if budget.max_trades_per_day is not None and trades_today >= budget.max_trades_per_day:
        return _exhausted(
            "trades_per_day_limit",
            Decimal(budget.max_trades_per_day),
            Decimal(trades_today),
            metrics,
            now,
            "当日成交次数达到单日上限",
        )
    return {"hit": False, "to_status": None, "reason_code": None, "reason": None, "evidence": {}}


def _evidence_subset(metrics: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "trade_count": metrics.get("trade_count"),
        "trades_today": metrics.get("trades_today"),
        "realized_pnl": metrics.get("realized_pnl"),
        "realized_pnl_today": metrics.get("realized_pnl_today"),
        "daily_loss": metrics.get("daily_loss"),
        "cumulative_loss": metrics.get("cumulative_loss"),
        "drawdown_pct": metrics.get("drawdown_pct"),
        "gaps": list(metrics.get("gaps") or []),
    }


def _exhausted(
    limit_name: str,
    threshold: Decimal,
    observed: Decimal,
    metrics: Mapping[str, Any],
    now: datetime,
    reason: str,
) -> dict[str, Any]:
    return {
        "hit": True,
        "to_status": "exhausted",
        "reason_code": limit_name,
        "reason": f"{reason}（{observed} ≥ {threshold}）",
        "evidence": {
            "limit": limit_name,
            "threshold": float(threshold),
            "observed": float(observed),
            "as_of": now.isoformat(),
            "metrics": _evidence_subset(metrics),
        },
    }


def check_buy_order(
    budget: TrialBudget,
    metrics: Mapping[str, Any],
    *,
    amount: Decimal,
    est_fee: Decimal,
    now: datetime,
) -> dict[str, Any]:
    """在已有硬风控之后，对试购买单再做试验边界校验（纯函数）。

    返回 `{"exhaust": <check_limits 结果或 None>, "block": {"code","message","detail"}|None}`。
    顺序：先判自动停用（亏损/回撤/次数/期限），再判下单边界（单笔最大亏损、最大仓位%）。
    """
    exhaust = check_limits(budget, metrics, now=now)
    if exhaust["hit"]:
        return {"exhaust": exhaust, "block": None}
    if budget.status == "paused":
        return {
            "exhaust": None,
            "block": {
                "code": "strategy.trial_budget.paused",
                "message": "试验预算已暂停，不能开新仓；可 resume 后继续或另建新试验",
                "detail": {"budget_id": budget.id, "status": budget.status},
            },
        }
    if budget.status == "exhausted":
        return {
            "exhaust": None,
            "block": {
                "code": "strategy.trial_budget.exhausted",
                "message": "试验预算已耗尽/已停用，不能开新仓",
                "detail": {
                    "budget_id": budget.id,
                    "status": budget.status,
                    "status_reason": budget.status_reason,
                },
            },
        }
    if budget.status in ("expired", "retired"):
        return {
            "exhaust": None,
            "block": {
                "code": "strategy.trial_budget.not_active",
                "message": f"试验预算已是终态（{budget.status}），不能开新仓",
                "detail": {"budget_id": budget.id, "status": budget.status},
            },
        }
    worst_case_loss = money_value(amount) + money_value(est_fee)
    if (
        budget.max_loss_per_trade is not None
        and worst_case_loss > budget.max_loss_per_trade
    ):
        return {
            "exhaust": None,
            "block": {
                "code": "strategy.trial_budget.per_trade_limit",
                "message": (
                    f"单笔最大亏损将达 {worst_case_loss}（金额+预估费用），"
                    f"超过试验上限 {budget.max_loss_per_trade}"
                ),
                "detail": {
                    "budget_id": budget.id,
                    "worst_case_loss": float(worst_case_loss),
                    "max_loss_per_trade": float(budget.max_loss_per_trade),
                    "amount": float(money_value(amount)),
                    "est_fee": float(money_value(est_fee)),
                },
            },
        }
    if budget.max_position_pct is not None:
        if metrics.get("open_exposure") is None:
            return {
                "exhaust": None,
                "block": {
                    "code": "strategy.trial_budget.metrics_unavailable",
                    "message": "试验持仓市值因缺少行情无法计算，不能放行加仓（显式 gap，不按 0 处理）",
                    "detail": {
                        "budget_id": budget.id,
                        "gaps": list(metrics.get("gaps") or ["open_position_mark_missing"]),
                    },
                },
            }
        current_exposure = _dec(metrics.get("open_exposure") or 0)
        projected = current_exposure + money_value(amount)
        cap = _money(budget.baseline_equity * budget.max_position_pct)
        if projected > cap:
            return {
                "exhaust": None,
                "block": {
                    "code": "strategy.trial_budget.position_limit",
                    "message": (
                        f"试验仓位市值将达 {projected}，超过最大仓位上限 {cap}"
                        f"（基线权益 {budget.baseline_equity} × {budget.max_position_pct}）"
                    ),
                    "detail": {
                        "budget_id": budget.id,
                        "current_exposure": float(money_value(current_exposure)),
                        "order_amount": float(money_value(amount)),
                        "projected_exposure": float(money_value(projected)),
                        "max_position_value": float(cap),
                        "max_position_pct": float(budget.max_position_pct),
                        "baseline_equity": float(budget.baseline_equity),
                    },
                },
            }
    return {"exhaust": None, "block": None}


def validate_reason(reason: Any, *, required: bool = False) -> str | None:
    """暂停/退役/调整原因：去空白、限长；停用/退役必须写原因。"""
    cleaned = clean_text(
        reason, field_name="reason", max_len=MAX_REASON_LENGTH, required=required
    )
    return cleaned or None


def validate_trial_code(code: Any) -> str:
    value = validate_code(code, required=True)
    assert value is not None
    return value


def empty_metrics(budget: TrialBudget, now: datetime) -> dict[str, Any]:
    """没有成交时的空指标（不伪造行情）。"""
    return compute_budget_metrics([], budget=budget, today=now.date(), now=now)


def metrics_have_gaps(metrics: Mapping[str, Any]) -> bool:
    return bool(metrics.get("gaps"))


__all__ = [
    "BUDGET_STATUSES",
    "EDITABLE_STATUSES",
    "EVENT_TYPES",
    "MAX_IDEMPOTENCY_LENGTH",
    "MAX_NAME_LENGTH",
    "MAX_REASON_LENGTH",
    "TERMINAL_STATUSES",
    "UNSET",
    "TrialBudget",
    "check_buy_order",
    "check_limits",
    "compute_budget_metrics",
    "empty_metrics",
    "metrics_have_gaps",
    "money_value",
    "validate_budget_fields",
    "validate_reason",
    "validate_trial_code",
    "validate_update_fields",
]
