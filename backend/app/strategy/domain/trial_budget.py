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
from datetime import date, datetime, timedelta, timezone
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
CN_TZ = timezone(timedelta(hours=8))
#: `check_limits` 的自动停用原因码；守卫/路由按此映射 `strategy.trial_budget.<reason_code>`。
LIMIT_REASON_CODES: frozenset[str] = frozenset(
    {
        "deadline_reached",
        "daily_loss_limit",
        "cumulative_loss_limit",
        "drawdown_limit",
        "trades_total_limit",
        "trades_per_day_limit",
    }
)


def _cn_dt(value: datetime) -> datetime:
    """统一转成 Asia/Shanghai（+08:00）；无时区输入按北京时间理解。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=CN_TZ)
    return value.astimezone(CN_TZ)


def _cn_day(value: datetime) -> date:
    return _cn_dt(value).date()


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
    if deadline is None and all(value is None for value in limits.values()):
        raise InvalidArgument(
            "至少设置一条试验上限（金额/回撤/仓位/次数/期限之一）",
            code="strategy.trial_budget.no_limits",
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
    today: date | None = None,
    now: datetime,
    marks: Mapping[str, float | Decimal | None] | None = None,
    position_costs: Mapping[str, Mapping[str, Any]] | None = None,
    pending_buys: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """从试验成交归属流水（trial_budget_trade，按时间升序）重算指标。

    `trades` 每项：`side, code, price, qty, amount, fee, traded_at, order_id`。
    - 买入费用计入持仓成本基础；卖出按**试验自身剩余成本基础的比例**扣减，
      已实现盈亏 = 卖出净额（成交额 - 费用） - 扣减成本基础（含买入费用）。
    - 当前权益估值 = `baseline_equity + 已实现盈亏 + 未实现盈亏`（未实现 =
      持仓市值 - 剩余成本基础）；不得把持仓市值直接当盈亏。
    - 回撤：已实现权益路径（baseline + 累计已实现）的最差峰谷，再与当前按市值
      估值的权益回撤取较大者；缺 mark 时无法求值 → 显式 gap 且 `equity_estimate`
      /`drawdown_*` 为 `None`（不伪造）。
    - 在途未成交买单剩余敞口 = Σ(剩余数量 × 委托价)，不含费用独立列为
      `pending_buy_fee_estimate`；`committed_exposure = open_exposure + pending_buy_exposure`。
    - 日期一律按 Asia/Shanghai 归一化后比较「今日」。
    """
    marks = marks or {}
    gaps: list[str] = []
    observed_today = _cn_day(now)
    effective_today = observed_today if today is None else today
    normalized: list[tuple[datetime, int, Mapping[str, Any]]] = []
    for raw in trades:
        traded_at_raw = raw.get("traded_at")
        traded_at = (
            _cn_dt(traded_at_raw)
            if isinstance(traded_at_raw, datetime)
            else datetime.min.replace(tzinfo=CN_TZ)
        )
        try:
            row_id = int(raw.get("id") or 0)
        except (TypeError, ValueError):
            row_id = 0
        normalized.append((traded_at, row_id, raw))
    normalized.sort(key=lambda item: (item[0], item[1]))

    seen_ids: set[int] = set()
    fees_total = Decimal(0)
    realized_total = Decimal(0)
    realized_today = Decimal(0)
    trade_count = 0
    trades_today = 0
    buy_count = 0
    sell_count = 0
    order_ids: set[Any] = set()
    open_qty: dict[str, int] = {}
    cost_basis: dict[str, Decimal] = {}
    sell_pnls: list[Decimal] = []
    peak_realized = budget.baseline_equity
    worst_realized_dd = Decimal(0)
    for traded_at, _row_id, trade in normalized:
        if _row_id and _row_id in seen_ids:
            # 同一成交归属行重复出现（重放/重启重算）只计一次
            continue
        if _row_id:
            seen_ids.add(_row_id)
        amount = _money(_dec(trade.get("amount") or 0))
        fee = _money(_dec(trade.get("fee") or 0))
        code = str(trade.get("code") or "")
        side = str(trade.get("side") or "").lower()
        qty = int(trade.get("qty") or 0)
        if qty <= 0:
            gaps.append("non_positive_trade_qty")
            continue
        trade_count += 1
        fees_total += fee
        if trade.get("order_id") is not None:
            order_ids.add(trade.get("order_id"))
        if traded_at.date() == effective_today:
            trades_today += 1
        if side == "buy":
            buy_count += 1
            open_qty[code] = open_qty.get(code, 0) + qty
            cost_basis[code] = cost_basis.get(code, Decimal(0)) + amount + fee
        elif side == "sell":
            sell_count += 1
            prev_qty = open_qty.get(code, 0)
            prev_basis = cost_basis.get(code, Decimal(0))
            if prev_qty <= 0 or qty > prev_qty:
                # 无对应试验持仓或超卖：无法归属成本，显式 gap 且不计入已实现盈亏
                gaps.append("sell_exceeds_open_qty")
                continue
            if qty == prev_qty:
                cost_removed = prev_basis
                remaining_qty = 0
                remaining_basis = Decimal(0)
            else:
                cost_removed = _money(
                    prev_basis * Decimal(qty) / Decimal(prev_qty)
                )
                remaining_qty = prev_qty - qty
                remaining_basis = prev_basis - cost_removed
            if remaining_qty == 0:
                open_qty.pop(code, None)
                cost_basis.pop(code, None)
            else:
                open_qty[code] = remaining_qty
                cost_basis[code] = remaining_basis
            pnl = _money(amount - fee - cost_removed)
            sell_pnls.append(pnl)
            realized_total += pnl
            if traded_at.date() == effective_today:
                realized_today += pnl
            realized_equity_now = budget.baseline_equity + realized_total
            peak_realized = max(peak_realized, realized_equity_now)
            worst_realized_dd = max(
                worst_realized_dd, peak_realized - realized_equity_now
            )
        else:
            gaps.append("unknown_trade_side")

    current_realized_equity = budget.baseline_equity + realized_total

    open_positions: list[dict[str, Any]] = []
    exposure = Decimal(0)
    unrealized_total = Decimal(0)
    exposure_gap = False
    for code, qty in sorted(open_qty.items()):
        mark = marks.get(code)
        mark_value: Decimal | None = None
        if mark is not None and not isinstance(mark, bool):
            try:
                parsed_mark = _dec(mark)
            except InvalidArgument:
                parsed_mark = Decimal(0)
            if parsed_mark > 0:
                mark_value = parsed_mark
        basis = cost_basis.get(code, Decimal(0))
        position_row = (position_costs or {}).get(code) or {}
        last_price = position_row.get("last_price")
        avg_cost = _money(basis / Decimal(qty)) if qty > 0 else None
        market_value: Decimal | None = None
        unrealized: Decimal | None = None
        if mark_value is not None:
            market_value = _money(mark_value * qty)
            unrealized = _money(market_value - basis)
            exposure += market_value
            unrealized_total += unrealized
        else:
            exposure_gap = True
        open_positions.append(
            {
                "code": code,
                "qty": qty,
                "cost_basis": float(_money(basis)),
                "avg_cost": float(avg_cost) if avg_cost is not None else None,
                "mark_price": float(mark_value) if mark_value is not None else None,
                "market_value": float(market_value) if market_value is not None else None,
                "unrealized_pnl": float(unrealized) if unrealized is not None else None,
                "last_price": _f(last_price),
                "price_status": "ok" if market_value is not None else "gap",
            }
        )
    if exposure_gap and "open_position_mark_missing" not in gaps:
        gaps.append("open_position_mark_missing")

    # 在途未成交买单剩余敞口（按限价，不含费用；费用独立列出）
    pending_buys = pending_buys or []
    pending_exposure = Decimal(0)
    pending_fee_estimate = Decimal(0)
    pending_order_ids: set[Any] = set()
    pending_rows = 0
    for item in pending_buys:
        remaining_qty = int(item.get("remaining_qty") or 0)
        if remaining_qty <= 0:
            continue
        price = _money(_dec(item.get("price") or 0))
        remaining_amount_raw = item.get("remaining_amount")
        remaining_amount = (
            _money(_dec(remaining_amount_raw))
            if remaining_amount_raw is not None
            else _money(price * Decimal(remaining_qty))
        )
        remaining_fee_raw = item.get("remaining_est_fee")
        remaining_fee = (
            _money(_dec(remaining_fee_raw))
            if remaining_fee_raw is not None
            else Decimal(0)
        )
        pending_exposure += remaining_amount
        pending_fee_estimate += remaining_fee
        pending_rows += 1
        oid = item.get("order_id")
        if oid is not None:
            pending_order_ids.add(oid)
    pending_count = len(pending_order_ids) if pending_order_ids else pending_rows

    equity_estimate: Decimal | None = None
    unrealized_pnl: float | None = None
    peak_equity: Decimal | None = None
    drawdown_amount: Decimal | None = None
    if not exposure_gap:
        equity_estimate = _money(current_realized_equity + unrealized_total)
        unrealized_pnl = float(_money(unrealized_total))
        peak_equity = max(peak_realized, equity_estimate)
        drawdown_amount = max(
            worst_realized_dd,
            max(Decimal(0), peak_equity - equity_estimate),
        )
    if budget.baseline_equity > 0:
        drawdown_pct: float | None = (
            round(float(drawdown_amount / budget.baseline_equity), 6)
            if drawdown_amount is not None
            else None
        )
    else:
        drawdown_pct = None
        gaps.append("baseline_equity_zero")

    open_exposure_output = None if exposure_gap else float(_money(exposure))
    if exposure_gap or budget.baseline_equity <= 0:
        open_exposure_pct: float | None = None
    else:
        open_exposure_pct = round(
            float(exposure / budget.baseline_equity), 6
        )
    committed_exposure_output = (
        None
        if exposure_gap
        else float(_money(exposure + pending_exposure))
    )
    committed_exposure_pct = (
        round(float((exposure + pending_exposure) / budget.baseline_equity), 6)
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
        "trade_count": trade_count,
        "order_count": len(order_ids),
        "trades_today": trades_today,
        "buy_count": buy_count,
        "sell_count": sell_count,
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
        "unrealized_pnl": unrealized_pnl,
        "open_positions": open_positions,
        "open_exposure": open_exposure_output,
        "open_exposure_pct": open_exposure_pct,
        "pending_buy_exposure": float(_money(pending_exposure)),
        "pending_buy_count": pending_count,
        "pending_buy_fee_estimate": float(_money(pending_fee_estimate)),
        "committed_exposure": committed_exposure_output,
        "committed_exposure_pct": committed_exposure_pct,
        "equity_estimate": float(equity_estimate) if equity_estimate is not None else None,
        "peak_equity": float(_money(peak_equity)) if peak_equity is not None else None,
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


def _status_block(budget: TrialBudget) -> dict[str, Any]:
    """非 active 状态的具体拒单码：区分 paused/exhausted/expired/retired 与停用原因。"""
    evidence = budget.trigger_evidence if isinstance(budget.trigger_evidence, Mapping) else {}
    reason_code = evidence.get("reason_code") or budget.status_reason
    detail: dict[str, Any] = {
        "budget_id": budget.id,
        "status": budget.status,
        "reason_code": reason_code,
        "status_reason": budget.status_reason,
    }
    if budget.status == "exhausted" and reason_code in LIMIT_REASON_CODES:
        code = f"strategy.trial_budget.{reason_code}"
        message = f"试验预算已耗尽停用（{reason_code}），不能开新仓"
    elif budget.status == "paused":
        code = "strategy.trial_budget.paused"
        message = "试验预算已暂停，不能开新仓；可 resume 后继续或另建新试验"
    elif budget.status == "exhausted":
        code = "strategy.trial_budget.exhausted"
        message = "试验预算已耗尽/已停用，不能开新仓"
    elif budget.status == "expired":
        code = "strategy.trial_budget.expired"
        message = "试验预算已到期失效，不能开新仓"
    else:
        code = "strategy.trial_budget.retired"
        message = "试验预算已退役，不能开新仓"
    return {"code": code, "message": message, "detail": detail}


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
    顺序：先判自动停用（亏损/回撤/次数/期限），再判状态与下单边界（单笔最大亏损、
    最大仓位%）；任一已配置上限因缺 mark 等无法求值 → fail-closed `metrics_unavailable`。
    """
    exhaust = check_limits(budget, metrics, now=now)
    if exhaust["hit"]:
        return {"exhaust": exhaust, "block": None}
    if budget.status != "active":
        return {"exhaust": None, "block": _status_block(budget)}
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
    if budget.max_drawdown_pct is not None and metrics.get("drawdown_pct") is None:
        return {
            "exhaust": None,
            "block": {
                "code": "strategy.trial_budget.metrics_unavailable",
                "message": (
                    "试验持仓因缺少行情无法求出回撤，不能放行加仓（显式 gap，不按 0 处理）"
                ),
                "detail": {
                    "budget_id": budget.id,
                    "limit": "max_drawdown_pct",
                    "gaps": list(
                        metrics.get("gaps") or ["open_position_mark_missing"]
                    ),
                },
            },
        }
    if budget.max_position_pct is not None:
        if (
            metrics.get("open_exposure") is None
            or metrics.get("pending_buy_exposure") is None
        ):
            return {
                "exhaust": None,
                "block": {
                    "code": "strategy.trial_budget.metrics_unavailable",
                    "message": (
                        "试验持仓市值/在途买单敞口无法计算，不能放行加仓"
                        "（显式 gap，不按 0 处理）"
                    ),
                    "detail": {
                        "budget_id": budget.id,
                        "limit": "max_position_pct",
                        "gaps": list(
                            metrics.get("gaps") or ["open_position_mark_missing"]
                        ),
                    },
                },
            }
        current_exposure = _dec(metrics.get("open_exposure") or 0)
        pending_exposure = _dec(metrics.get("pending_buy_exposure") or 0)
        projected = current_exposure + pending_exposure + money_value(amount)
        cap = _money(budget.baseline_equity * budget.max_position_pct)
        if projected > cap:
            return {
                "exhaust": None,
                "block": {
                    "code": "strategy.trial_budget.position_limit",
                    "message": (
                        f"试验仓位市值（含在途买单）将达 {projected}，"
                        f"超过最大仓位上限 {cap}"
                        f"（基线权益 {budget.baseline_equity} × {budget.max_position_pct}）"
                    ),
                    "detail": {
                        "budget_id": budget.id,
                        "current_exposure": float(money_value(current_exposure)),
                        "pending_buy_exposure": float(money_value(pending_exposure)),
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
    """暂停/退役/调整原因：去空白、限长；停用/退役必须写原因（专用错误码）。"""
    if reason is None:
        if required:
            raise InvalidArgument(
                "暂停/退役/调整必须填写原因", code="strategy.trial_budget.reason_required"
            )
        return None
    if not isinstance(reason, str):
        raise InvalidArgument(
            "原因必须是字符串", code="strategy.trial_budget.invalid_reason"
        )
    cleaned = reason.strip()
    if not cleaned:
        if required:
            raise InvalidArgument(
                "暂停/退役/调整必须填写原因", code="strategy.trial_budget.reason_required"
            )
        return None
    if len(cleaned) > MAX_REASON_LENGTH:
        raise InvalidArgument(
            f"原因最长 {MAX_REASON_LENGTH} 字符",
            code="strategy.trial_budget.invalid_reason",
        )
    return cleaned


def validate_trial_code(code: Any) -> str:
    value = validate_code(code, required=True)
    assert value is not None
    return value


def trial_positions_by_budget(
    allocations: Sequence[Mapping[str, Any]],
) -> dict[int, dict[str, Any]]:
    """按时间重放试验归属分片，得到每个预算在账户+代码上的未平仓快照。

    返回仅含 `qty > 0` 的预算：`{budget_id: {qty, cost_basis, avg_cost,
    first_opened_at, first_ref}}`。`lots` 仅用于跨预算卖出 FIFO 的「最早未平仓
    买入优先」排序；成本金额仍按移动加权平均（与 `compute_budget_metrics` 一致）。
    """
    ordered: list[tuple[datetime, int, Mapping[str, Any]]] = []
    for raw in allocations:
        traded_raw = raw.get("traded_at")
        traded_at = (
            _cn_dt(traded_raw)
            if isinstance(traded_raw, datetime)
            else datetime.min.replace(tzinfo=CN_TZ)
        )
        try:
            row_id = int(raw.get("id") or raw.get("trade_id") or 0)
        except (TypeError, ValueError):
            row_id = 0
        ordered.append((traded_at, row_id, raw))
    ordered.sort(key=lambda item: (item[0], item[1]))

    states: dict[int, dict[str, Any]] = {}
    for traded_at, _row_id, row in ordered:
        try:
            budget_id = int(row.get("budget_id") or 0)
            if budget_id <= 0:
                continue
        except (TypeError, ValueError):
            continue
        state = states.setdefault(
            budget_id,
            {"qty": 0, "cost_basis": Decimal(0), "lots": []},
        )
        side = str(row.get("side") or "").lower()
        qty = int(row.get("qty") or 0)
        if qty <= 0:
            continue
        amount = _money(_dec(row.get("amount") or 0))
        fee = _money(_dec(row.get("fee") or 0))
        if side == "buy":
            state["qty"] = int(state["qty"]) + qty
            state["cost_basis"] = state["cost_basis"] + amount + fee
            state["lots"].append(
                {
                    "qty": qty,
                    "opened_at": traded_at,
                    "ref": int(row.get("trade_id") or row.get("order_id") or 0),
                }
            )
        elif side == "sell":
            prev_qty = int(state["qty"])
            if prev_qty <= 0:
                continue
            take = min(qty, prev_qty)
            prev_basis = state["cost_basis"]
            if take >= prev_qty:
                cost_removed = prev_basis
                state["qty"] = 0
                state["cost_basis"] = Decimal(0)
                state["lots"] = []
            else:
                cost_removed = _money(prev_basis * Decimal(take) / Decimal(prev_qty))
                state["qty"] = prev_qty - take
                state["cost_basis"] = prev_basis - cost_removed
                left = take
                lots = state["lots"]
                while left > 0 and lots:
                    lot = lots[0]
                    if int(lot["qty"]) <= left:
                        left -= int(lot["qty"])
                        lots.pop(0)
                    else:
                        lot["qty"] = int(lot["qty"]) - left
                        left = 0
    out: dict[int, dict[str, Any]] = {}
    for budget_id, state in states.items():
        qty = int(state["qty"])
        if qty <= 0:
            continue
        lots = state["lots"]
        basis = _money(state["cost_basis"])
        out[budget_id] = {
            "qty": qty,
            "cost_basis": basis,
            "avg_cost": _money(basis / Decimal(qty)),
            "first_opened_at": lots[0]["opened_at"] if lots else None,
            "first_ref": lots[0]["ref"] if lots else None,
        }
    return out


def empty_metrics(
    budget: TrialBudget,
    now: datetime,
    *,
    pending_buys: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """没有成交时的空指标（不伪造行情）。"""
    return compute_budget_metrics(
        [],
        budget=budget,
        today=_cn_day(now),
        now=now,
        pending_buys=pending_buys,
    )


def metrics_have_gaps(metrics: Mapping[str, Any]) -> bool:
    return bool(metrics.get("gaps"))


__all__ = [
    "BUDGET_STATUSES",
    "EDITABLE_STATUSES",
    "EVENT_TYPES",
    "LIMIT_REASON_CODES",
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
    "trial_positions_by_budget",
    "validate_budget_fields",
    "validate_reason",
    "validate_trial_code",
    "validate_update_fields",
]
