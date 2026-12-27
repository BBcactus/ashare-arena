"""服务端原生止损/止盈（OCO）绑定与联动（`docs/design/execution-chain.md` §5）。

职责边界（本片 S1）：

- `bind`：`order_place(protect=...)` 时把保护意图写成 `pending_fill` 触发单；
- `on_buy_fill`：父买单成交 → 两腿 `armed`、解析 pct 价、按成交量定预留；
- `reconcile_position`：持仓变化后按「组预留 ≤ 持仓」重算，缩到 0 整组取消；
- `on_parent_terminal`：父买单撤/废 → 取消 `pending_fill`，已 `armed` 不动；
- `on_child_terminal` / `on_child_rejected`：子单终态 → 回 `armed`（≤3 次重试）或 `rejected`；
- `cancel`：人工撤触发单，OCO 默认整组。

**事务边界**：`on_buy_fill` / `reconcile_position` / `on_parent_terminal` 由撮合结算
`settle_fills` 或撤单用例在**同一事务**里调用，只改 `oms_order_trigger`，绝不下单；
子单的 `place_order` 由 `trigger_engine` 在另一事务里发起（§5.7）。

**预留口径**：`reserved_qty` 是逻辑预留，不写 `position.frozen_qty`（§5.8）。
OCO 两腿共享同一份预留，查询时按组去重，不叠加。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID, uuid4

from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.trading_rules import CENT, Side, round_price
from app.trading.domain.models import Order, OrderStatus, Position
from app.trading.domain.ports import TradingRepository
from app.trading.domain.protection_pricing import ratio_price
from app.trading.domain.trigger import (
    ActionSpec,
    OcoRole,
    OrderTrigger,
    TriggerKind,
    TriggerSpec,
    TriggerStatus,
)

#: 保护子单失败后的最大重试次数（§5.6）。
MAX_PROTECTION_RETRY = 3

#: 仍在「未终结、可被保护逻辑调整」的状态。
PROTECTION_ACTIVE = (
    TriggerStatus.PENDING_FILL,
    TriggerStatus.ARMED,
    TriggerStatus.PAUSED,
    TriggerStatus.CHILD_LIVE,
)

_ALLOWED_ACTIONS = {"far_limit", "opposite_best", "own_best", "limit"}

#: 引擎扫描时可评估的状态。
EVALUABLE = (TriggerStatus.ARMED,)

#: 保护价格上限。**这是防溢出/防误输入的天花板，不是业务规则**：
#: 触发单把价格存进 jsonb，超过这个量级一定是单位/小数点写错（如把万元当元）。
#: 下限是分（`CENT`），同时保证量化后的值不会退化成 0.00 让止损永不命中。
MAX_PROTECT_PRICE = Decimal(1000000)

#: `opposite_best` 的让价上限（100%）。超过这个值不是业务策略，是误输入：
#: 触发时要算 `requested * (1 ± bps/10000)`，极端值会让 `round_price` 抛
#: `InvalidOperation`，该腿每轮异常且没有 `last_block_reason`。
MAX_ACTION_BUFFER_BPS = Decimal(10000)


def _dec(value: Any, *, field: str) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except Exception as exc:
        raise InvalidArgument(f"{field} 不是合法数字", code="trigger.price_invalid") from exc
    if not parsed.is_finite():
        raise InvalidArgument(f"{field} 不是合法数字", code="trigger.price_invalid")
    return parsed


def _price(value: Any, *, field: str) -> Decimal:
    """解析保护价并量化到分；拒绝越界或不足一分精度的输入。

    `round_price` 在默认 28 位精度下对 `1e100` 这类值会抛 `InvalidOperation`，
    以前它从 `build_protection_triggers` 漏出去变成 500（父单已入队、资金已冻结，
    回滚后才报错）；`1e-100` 则被静默量化成 `0.00`，触发单变成「price lte 0.00」
    永不命中——等于没有止损。两者都必须在持久化之前转成领域错误。

    价格必须是分的整数倍（允许 `"10.500"` 这类尾零，`Decimal` 数值相等），
    区间 `CENT..MAX_PROTECT_PRICE`。返回量化后的值，后续相对比较都用它。
    """
    parsed = _dec(value, field=field)
    try:
        rounded = round_price(parsed)
    except (InvalidOperation, ArithmeticError, ValueError) as exc:
        raise InvalidArgument(
            f"{field} 超出可表示范围",
            code="trigger.price_invalid",
            detail={"field": field, "value": str(value)},
        ) from exc
    if rounded != parsed:
        raise InvalidArgument(
            f"{field} 价格必须是 0.01 的整数倍（最多两位小数）",
            code="trigger.price_invalid",
            detail={"field": field, "value": str(value)},
        )
    if rounded < CENT or rounded > MAX_PROTECT_PRICE:
        raise InvalidArgument(
            f"{field} 必须在 {CENT}–{MAX_PROTECT_PRICE} 之间",
            code="trigger.price_invalid",
            detail={"field": field, "value": str(value)},
        )
    return rounded


def _quote_price(value: Any) -> Decimal:
    """现价量化到分后再参与相对比较。

    交易价格的存储精度是 `Numeric(10,3)`（`shared/infra/columns.py`），三位小数
    现价是合法输入（如 `10.004`）。若拿未量化的现价与已量化的保护价比，会出现
    「两边量化后都是 10.00、却按 10.00 < 10.004 放行」的绕过；这里与保护价用
    同一个 `round_price`，并保持 `quote.missing` 的既有错误码。
    """
    try:
        rounded = round_price(_dec(value, field="current_price"))
    except InvalidArgument as exc:
        raise InvalidArgument(
            "当前行情价缺失，无法绑定止损/止盈", code="quote.missing"
        ) from exc
    except (InvalidOperation, ArithmeticError, ValueError) as exc:
        raise InvalidArgument(
            "当前行情价缺失，无法绑定止损/止盈", code="quote.missing"
        ) from exc
    if rounded <= 0:
        raise InvalidArgument(
            "当前行情价缺失，无法绑定止损/止盈", code="quote.missing"
        )
    return rounded


def _pct_level(
    ratio: Decimal, current: Decimal, *, field: str
) -> Decimal:
    """按绑定时现价解析 pct 腿的绝对价，并校验它落在可表示区间。

    pct 在成交激活时按 `position.cost_price` 解析；绑定期的现价是当时能做到的
    最好预检。`-100` 附近的比例会把价格算成 0.00（如现价 10.00、`-99.99%`
    → 0.001 → 量化 0.00），触发单随后永远处于 `trigger.invalid_spec`——与
    `stop_loss_price=1e-100` 是同一种「看起来有止损、实际永不触发」。
    """
    try:
        resolved = round_price(
            current * (Decimal(1) + ratio / Decimal(100))
        )
    except (InvalidOperation, ArithmeticError, ValueError) as exc:
        raise InvalidArgument(
            f"{field} {ratio}% 解析价超出可表示范围",
            code="trigger.price_invalid",
            detail={"field": field, "value": str(ratio)},
        ) from exc
    if resolved < CENT or resolved > MAX_PROTECT_PRICE:
        raise InvalidArgument(
            f"{field} {ratio}% 解析价 {resolved} 必须在 {CENT}–{MAX_PROTECT_PRICE} 之间",
            code="trigger.price_invalid",
            detail={"field": field, "value": str(ratio), "price": str(resolved)},
        )
    return resolved


def _spec_for(level: Decimal | None, pct: Decimal | None, *, op: str) -> TriggerSpec:
    spec: TriggerSpec = {"type": "price", "op": op}
    if level is not None:
        spec["value"] = str(round_price(level))
    if pct is not None:
        spec["pct"] = str(pct)
        spec["value"] = None  # 激活时按成本价解析
    return spec


def _action_for(
    raw: dict[str, Any] | None, *, default: ActionSpec, field: str = "action"
) -> ActionSpec:
    if raw is None:
        return dict(default)
    kind = str(raw.get("type") or "")
    if kind not in _ALLOWED_ACTIONS:
        raise InvalidArgument(
            f"不支持的触发动作: {kind or '<empty>'}",
            code="trigger.invalid_action",
            detail={"allowed": sorted(_ALLOWED_ACTIONS)},
        )
    action: ActionSpec = {"type": kind}
    if kind == "limit":
        # 动作限价与 stop/take 价共用同一套解析：极端值不能漏成 500，
        # 也不能静默量化成 0.00 让该腿永远不成交。
        price = _price(raw.get("price"), field=f"{field}.price")
        action["price"] = str(price)
    if kind == "opposite_best" and raw.get("buffer_bps") is not None:
        bps = _dec(raw.get("buffer_bps"), field=f"{field}.buffer_bps")
        if bps < 0 or bps > MAX_ACTION_BUFFER_BPS:
            raise InvalidArgument(
                f"buffer_bps 必须在 0–{MAX_ACTION_BUFFER_BPS} 之间（{MAX_ACTION_BUFFER_BPS} 基点 = 100%）",
                code="trigger.invalid_action",
                detail={"field": f"{field}.buffer_bps", "value": str(raw.get("buffer_bps"))},
            )
        action["buffer_bps"] = str(bps)
    return action


@dataclass(frozen=True, slots=True)
class ProtectSpec:
    """`validate_protect` 的产物：校验通过的保护参数（纯数据，不落库）。

    `place_order` 必须在**任何持久化之前**先跑校验（item 85 P0-1：拒单路径会
    commit 拒单事件/审计，已入队/已冻结的业务写不能被一起提交）；入队拿到
    `order.id` 后再用 `build_protection_triggers` 构造触发单。
    """

    has_stop: bool
    has_take: bool
    stop_level: Decimal | None
    stop_ratio: Decimal | None
    take_level: Decimal | None
    take_ratio: Decimal | None
    qty: int
    oco_group: UUID | None
    stop_action: ActionSpec
    take_action: ActionSpec


def validate_protect(
    protect: dict[str, Any],
    *,
    side: Side,
    qty: int,
    current_price: Decimal | None,
) -> ProtectSpec:
    """校验 protect 参数（纯函数，不落库；错误码与 `bind_protection` 同源）。

    只接受买单；价格/百分比每腿二选一；价格必须是分的整数倍且在
    `CENT..MAX_PROTECT_PRICE` 内，相对比较（止损低于现价 / 止盈高于现价，§5.2）
    也用**量化后的值**。
    """
    if current_price is None:
        # 没现价就没法判「止损低于现价 / 止盈高于现价」，宁可拒单也不绑一个错价
        raise InvalidArgument(
            "当前行情价缺失，无法绑定止损/止盈", code="quote.missing"
        )
    # 现价可能是三位小数（Numeric(10,3)），先量化到分，再与已量化的保护价
    # 做严格比较；否则两边量化后相等的输入会被未量化现价放行。
    current = _quote_price(current_price)
    if side is not Side.BUY:
        raise InvalidArgument(
            "protect 只能绑定在买入委托上（卖单本身就是退出动作）",
            code="trigger.protect_requires_buy",
        )

    stop_price = protect.get("stop_loss_price")
    take_price = protect.get("take_profit_price")
    stop_pct = protect.get("stop_loss_pct")
    take_pct = protect.get("take_profit_pct")

    if stop_price is not None and stop_pct is not None:
        raise InvalidArgument(
            "止损价与止损比例只能二选一", code="trigger.price_invalid"
        )
    if take_price is not None and take_pct is not None:
        raise InvalidArgument(
            "止盈价与止盈比例只能二选一", code="trigger.price_invalid"
        )
    has_stop = stop_price is not None or stop_pct is not None
    has_take = take_price is not None or take_pct is not None
    if not has_stop and not has_take:
        raise InvalidArgument(
            "protect 至少需要一条腿（止损或止盈）", code="trigger.protect_empty"
        )

    stop_level: Decimal | None = None
    stop_ratio: Decimal | None = None
    if stop_price is not None:
        stop_level = _price(stop_price, field="stop_loss_price")
        if stop_level >= current:
            raise InvalidArgument(
                f"止损价 {stop_level} 必须低于当前价 {current}（价格按 0.01 量化后比较）",
                code="trigger.price_invalid",
                detail={"stop_loss_price": str(stop_level), "price": str(current)},
            )
    if stop_pct is not None:
        stop_ratio = _dec(stop_pct, field="stop_loss_pct")
        if stop_ratio >= 0 or stop_ratio < Decimal(-100):
            raise InvalidArgument(
                "止损比例为负百分数（如 -5 表示回撤 5%）且不低于 -100",
                code="trigger.price_invalid",
            )
        # 绑定期预检：按当前现价解析出的绝对价必须至少是一分，否则成交激活后
        # 该腿会变成 `price lte 0.00`（或 value 缺失）永不触发。
        _pct_level(stop_ratio, current, field="stop_loss_pct")

    take_level: Decimal | None = None
    take_ratio: Decimal | None = None
    if take_price is not None:
        take_level = _price(take_price, field="take_profit_price")
        if take_level <= current:
            raise InvalidArgument(
                f"止盈价 {take_level} 必须高于当前价 {current}（价格按 0.01 量化后比较）",
                code="trigger.price_invalid",
                detail={"take_profit_price": str(take_level), "price": str(current)},
            )
    if take_pct is not None:
        take_ratio = _dec(take_pct, field="take_profit_pct")
        if take_ratio <= 0 or take_ratio > 100:
            raise InvalidArgument(
                "止盈比例为正百分数（如 10 表示盈利 10%）且不超过 100",
                code="trigger.price_invalid",
            )
        _pct_level(take_ratio, current, field="take_profit_pct")

    qty_raw = protect.get("qty")
    if qty_raw is None:
        protect_qty = qty
    else:
        try:
            protect_qty = int(qty_raw)
        except (TypeError, ValueError) as exc:
            raise InvalidArgument("protect.qty 必须是整数", code="trigger.invalid_qty") from exc
    if protect_qty <= 0 or protect_qty > qty:
        raise InvalidArgument(
            f"保护数量必须在 1..{qty} 之间",
            code="trigger.invalid_qty",
            detail={"qty": protect_qty, "order_qty": qty},
        )

    oco_group = uuid4() if (has_stop and has_take) else None
    return ProtectSpec(
        has_stop=has_stop,
        has_take=has_take,
        stop_level=stop_level,
        stop_ratio=stop_ratio,
        take_level=take_level,
        take_ratio=take_ratio,
        qty=protect_qty,
        oco_group=oco_group,
        stop_action=_action_for(
            protect.get("stop_action"),
            default={"type": "far_limit"},
            field="stop_action",
        ),
        take_action=_action_for(
            protect.get("take_action"),
            default={"type": "opposite_best", "buffer_bps": "0"},
            field="take_action",
        ),
    )


def build_protection_triggers(
    order: Order, spec: ProtectSpec, *, now: datetime
) -> list[OrderTrigger]:
    """按已校验的 spec 构造保护触发单（尚未落库；`order.id` 必须已存在）。"""

    def _make(
        *,
        kind: TriggerKind,
        role: OcoRole | None,
        trigger_spec: TriggerSpec,
        action: ActionSpec,
    ) -> OrderTrigger:
        return OrderTrigger(
            account_id=order.account_id,
            agent_id=order.agent_id,
            code=order.code,
            side=Side.SELL,
            kind=kind,
            status=TriggerStatus.PENDING_FILL,
            qty=spec.qty,
            reserved_qty=0,
            trigger_spec=trigger_spec,
            action_spec=action,
            oco_group=spec.oco_group,
            oco_role=role,
            parent_order_id=order.id,
            reason=order.reason,
            created_at=now,
            updated_at=now,
        )

    triggers: list[OrderTrigger] = []
    if spec.has_stop:
        triggers.append(
            _make(
                kind=TriggerKind.OCO_STOP if spec.oco_group else TriggerKind.STOP_LOSS,
                role=OcoRole.STOP if spec.oco_group else None,
                trigger_spec=_spec_for(spec.stop_level, spec.stop_ratio, op="lte"),
                action=spec.stop_action,
            )
        )
    if spec.has_take:
        triggers.append(
            _make(
                kind=TriggerKind.OCO_PROFIT if spec.oco_group else TriggerKind.TAKE_PROFIT,
                role=OcoRole.PROFIT if spec.oco_group else None,
                trigger_spec=_spec_for(spec.take_level, spec.take_ratio, op="gte"),
                action=spec.take_action,
            )
        )
    return triggers


def bind_protection(
    order: Order,
    protect: dict[str, Any],
    *,
    current_price: Decimal | None,
    now: datetime,
) -> list[OrderTrigger]:
    """把 `protect` 参数解析成保护触发单（尚未落库）。

    校验与构造拆成两步：`place_order` 先调 `validate_protect` 做前置校验，
    入队后再调本函数（需要 `order.id` 回填 `parent_order_id`）。

    **应用代码已不再调用**（`place_order` 直接走 `validate_protect` +
    `build_protection_triggers`）；仅保留给测试与既有调用方的兼容包装，
    新代码请直接用两步式。
    """
    spec = validate_protect(
        protect, side=order.side, qty=order.qty, current_price=current_price
    )
    return build_protection_triggers(order, spec, now=now)


def resolved_stop_price(spec: TriggerSpec) -> Decimal | None:
    value = spec.get("value")
    return None if value is None else _dec(value, field="trigger.value")


def trigger_payload(trigger: OrderTrigger) -> dict[str, Any]:
    """对外的触发单投影（REST/MCP 共用）。"""
    spec = trigger.trigger_spec or {}
    price = spec.get("value")
    return {
        "trigger_id": trigger.id,
        "account_id": trigger.account_id,
        "agent_id": trigger.agent_id,
        "code": trigger.code,
        "side": str(trigger.side),
        "kind": str(trigger.kind),
        "status": str(trigger.status),
        "qty": trigger.qty,
        "reserved_qty": trigger.reserved_qty,
        "oco_group": trigger.oco_group,
        "oco_role": str(trigger.oco_role) if trigger.oco_role else None,
        "parent_order_id": trigger.parent_order_id,
        "child_order_id": trigger.child_order_id,
        "fire_seq": trigger.fire_seq,
        "retry_count": trigger.retry_count,
        "stop_price": price if spec.get("op") == "lte" else None,
        "take_profit_price": price if spec.get("op") == "gte" else None,
        "trigger_price": price,
        "action": dict(trigger.action_spec or {}),
        "last_block_reason": trigger.last_block_reason,
        "last_block_at": trigger.last_block_at,
        "armed_at": trigger.armed_at,
        "triggered_at": trigger.triggered_at,
        "valid_until": trigger.valid_until,
        "expires_reason": trigger.expires_reason,
        "reason": trigger.reason,
        "created_at": trigger.created_at,
    }


def protection_summary(triggers: list[OrderTrigger]) -> dict[str, Any] | None:
    """下单返回的 `protection` 块；没有保护触发单时返回 `None`。"""
    if not triggers:
        return None
    stops = [t for t in triggers if t.oco_role in (OcoRole.STOP, None) and t.kind in (TriggerKind.OCO_STOP, TriggerKind.STOP_LOSS)]
    takes = [t for t in triggers if t.oco_role in (OcoRole.PROFIT, None) and t.kind in (TriggerKind.OCO_PROFIT, TriggerKind.TAKE_PROFIT)]
    return {
        "oco_group": triggers[0].oco_group,
        "trigger_ids": [t.id for t in triggers],
        "status": str(triggers[0].status),
        "stop_price": resolved_stop_price(stops[0].trigger_spec) if stops else None,
        "take_profit_price": resolved_stop_price(takes[0].trigger_spec) if takes else None,
    }


def _ordered_group(triggers: list[OrderTrigger]) -> list[list[OrderTrigger]]:
    """按 oco_group 分组（单腿各自一组），组间按最早 id 排序（§5.6 从旧到新缩减）。"""
    groups: dict[object, list[OrderTrigger]] = {}
    for trigger in triggers:
        key = trigger.oco_group if trigger.oco_group is not None else f"single:{trigger.id}"
        groups.setdefault(key, []).append(trigger)
    ordered = sorted(groups.values(), key=lambda legs: min(t.id or 0 for t in legs))
    return ordered


def _group_reserved(legs: list[OrderTrigger]) -> int:
    return max((t.reserved_qty for t in legs), default=0)


async def on_buy_fill(
    repo: TradingRepository,
    order: Order,
    position: Position | None,
    *,
    now: datetime,
) -> None:
    """父买单成交/部分成交：激活保护腿（§5.7）。

    `reserved_qty = min(trigger.qty, order.filled_qty)`；pct 口径在第一次激活时按
    `position.cost_price` 解析成绝对值并写回，之后不随价格漂移。
    """
    if order.side is not Side.BUY or order.id is None:
        return
    triggers = await repo.list_triggers_by_parent_order(order.id)
    if not triggers:
        return
    for trigger in triggers:
        if trigger.status not in (TriggerStatus.PENDING_FILL, TriggerStatus.ARMED):
            continue
        fresh = trigger
        if trigger.status is TriggerStatus.PENDING_FILL:
            fresh = replace(
                trigger,
                status=TriggerStatus.ARMED,
                armed_at=trigger.armed_at or now,
                updated_at=now,
            )
        fresh = replace(
            fresh,
            reserved_qty=min(fresh.qty, order.filled_qty),
            updated_at=now,
        )
        resolved_spec, unresolvable = _resolve_pct(
            fresh.trigger_spec, position, now
        )
        fresh = replace(fresh, trigger_spec=resolved_spec)
        if unresolvable:
            # 绑定期用现价预检过；成交价（成本价）可能与绑定时不同，仍可能把
            # pct 解析到不足一分。留成 armed 只会每轮 no_data 且 agent 无感，
            # 直接终结该腿，查询/拒因里能看到 `trigger.price_unresolvable`。
            fresh = replace(
                fresh,
                status=TriggerStatus.REJECTED,
                reason="trigger.price_unresolvable",
                reserved_qty=0,
            )
        await repo.save_trigger(fresh)


def _resolve_pct(
    spec: TriggerSpec, position: Position | None, now: datetime
) -> tuple[TriggerSpec, bool]:
    """把 pct 条件解析成按成本价的绝对价格（已解析过则保持不变）。

    返回 `(spec, unresolvable)`；后者为 `True` 表示成本价解析出的绝对价不足
    一分或超过保护价格上限——该腿永远无法触发，调用方应直接终结它。
    """
    pct = spec.get("pct")
    if pct is None or spec.get("value") is not None:
        return spec, False
    if position is None or position.cost_price <= 0:
        return spec, False
    price = ratio_price(position.cost_price, _dec(pct, field="trigger.pct"))
    if price < CENT or price > MAX_PROTECT_PRICE:
        return spec, True
    resolved = dict(spec)
    resolved["value"] = str(price)
    resolved["resolved_at"] = now.isoformat()
    resolved["cost_price"] = str(position.cost_price)
    return resolved, False


#: `reconcile_position` 的取数窗口上限（id 降序，跨代码共享，A1 第 13 轮 A13-1）。
_RECONCILE_WINDOW_LIMIT = 200

#: `reconcile_position` 的重算状态口径：窗口取数与定向补取必须用同一集合，否则
#: 「补取到的腿」和「窗口里的腿」不是同一批东西（A1 第 15 轮 A15-1）。
_RECONCILE_ACTIVE_STATUSES = (
    TriggerStatus.ARMED,
    TriggerStatus.PAUSED,
    TriggerStatus.CHILD_LIVE,
)


def _reconcilable_leg(leg: OrderTrigger | None, code: str) -> bool:
    """这条腿是否属于本码本次重算的集合（同码、卖向、状态在口径内）。"""
    return (
        leg is not None
        and leg.code == code
        and leg.side is Side.SELL
        and leg.status in _RECONCILE_ACTIVE_STATUSES
    )


async def reconcile_position(
    repo: TradingRepository,
    account_id: UUID,
    code: str,
    position: Position | None,
    *,
    now: datetime,
    focus_trigger_id: int | None = None,
) -> bool:
    """持仓变化后按剩余持仓重算组预留（§5.6）。

    不关心是人工卖还是保护子单成交：组预留总量不得超过 `position.qty_total`，
    从最新组往后（id 小的先保留）缩减；某组降到 0 则整组 `cancelled`。
    「重算」不止改数字：本轮重算集合内（含整组并入补取的腿）`armed`/`paused` 的
    同组或后组腿 `keep == 0` 时会随本函数落 `cancelled`（`expires_reason=
    position_closed`），被改状态的是候选腿之外的腿（A1 第 13 轮 A13-2 口径订正、
    第 17 轮 Q9 措辞订正：整组并入后重算集合已不等于取数窗口的截断集，旧枚举把
    `keep == 0` 落 `cancelled` 的覆盖面写窄了，见 `trigger_engine` 侧）。

    返回值为取数覆盖判定（A1 第 13 轮 A13-1）：取数窗口是账户全部活跃腿的
    id 降序前 200 条（跨代码共享），同账户活跃腿超过 200 时待收口的旧腿会被
    挤出窗口、整条路径对它零写入。传 `focus_trigger_id` 时，True 表示该腿确已
    进入本轮重算集合，**且连同它所在的整个 OCO 组一起进入**（A1 第 15 轮 A15-1）：
    补取不止焦点单行，还按 `list_triggers_by_oco_group` 把同组的活跃兄弟腿并入——
    只补焦点一行时，被窗口挤出的兄弟带着旧 `reserved_qty` 留在库里，本函数按残缺
    集合算出的组预留（`_group_reserved` 取组内 max）会小于库内真实组预留，可以
    超过 `position.qty_total`，违反本 docstring 上面那条不变式。True 的口径到此
    为止是「焦点所在组进了集合」，**不是**「同账户同代码全部腿进了集合」：被窗口
    挤出的其它组的腿本轮仍零写入（形态与留痕见 `trigger_engine` 侧注释与
    `docs/changelog.md` 第 15 轮段）。
    补取到的本腿通常排 `_ordered_group` 升序的最前，但这是**窗口形态推出来的
    条件性结论**而非固有属性（A1 第 15 轮 A15-8 措辞订正）：窗口保留的是 id 降序
    前 200 条，所以被挤出的腿 id 必小于窗口内全部腿；整组并入后本组的排序键取到
    组内**可重算**成员的最早 id——只有过 `_reconcilable_leg` 的组员才进 `active`，
    `firing`/`filled`/`pending_fill` 与异码组员被过滤、不参与排序键（它可能仍是
    某条同样被挤出的兄弟腿，未必是本腿；A1 第 17 轮 Q7 措辞订正：原文写「组内
    **真实**最早 id」，越过了过滤口径）；本组在 `_ordered_group` 升序里因此排在
    **本轮重算集合内**最前、其 keep 只从 remaining 扣，不受窗口漏掉的后组影响——
    被 200 取数窗口挤出的其它组根本不进本轮集合，故「最前」只在本轮重算集合内
    可比，前提未变时才对库内全体组的次序有代表性（A1 第 17 轮 Q8 措辞订正：原文
    写「位次与库内一致」，超出可证范围）；前提一旦改变（窗口上限调大、或改按其它
    键下推分页使被补取腿的 id 不再小于窗口内腿），该排序结论就不成立。该腿已不在库或不再符合取数
    口径（code/side/状态不匹配）时返回 False，调用方不得据此计数。未传
    `focus_trigger_id` 时返回「窗口未被证实截断」（取回条数不足上限），撮合清算等
    无焦点路径沿用原行为、忽略该返回值。
    """
    triggers = await repo.list_triggers_by_account(
        account_id,
        statuses=list(_RECONCILE_ACTIVE_STATUSES),
        limit=_RECONCILE_WINDOW_LIMIT,
    )
    active = [t for t in triggers if t.code == code and t.side is Side.SELL]
    if focus_trigger_id is None:
        covered = len(triggers) < _RECONCILE_WINDOW_LIMIT
    else:
        focus = next((t for t in active if t.id == focus_trigger_id), None)
        if focus is None:
            # 定向补取本腿（A1 第 13 轮 A13-1）：把「计数=真实回写」从汇总侧
            # （G11-3）推进到取数侧——本腿不进集合就绝不落写、也绝不计数。
            leg = await repo.get_trigger(focus_trigger_id)
            if _reconcilable_leg(leg, code):
                active.append(leg)
                focus = leg
        covered = focus is not None
        if focus is not None and focus.oco_group is not None:
            # 整组并入（A1 第 15 轮 A15-1）：焦点与同组兄弟可以一起被挤出窗口，
            # 只补焦点会让 `_group_reserved` 在残缺集合上取 max，兄弟的旧超发值
            # 既不参与重算、也不被写回，之后随 `resume_siblings` 原样回到 armed
            # 继续参与触发。该查询按 `oco_group` 全取、无 limit，组不会被再次截断。
            seen = {t.id for t in active}
            for leg in await repo.list_triggers_by_oco_group(focus.oco_group):
                if leg.id in seen or not _reconcilable_leg(leg, code):
                    continue
                active.append(leg)
                seen.add(leg.id)
    if not active:
        return covered
    remaining = position.qty_total if position is not None else 0
    for legs in _ordered_group(active):
        reserved = _group_reserved(legs)
        keep = max(0, min(reserved, remaining))
        remaining -= keep
        for leg in legs:
            if leg.status is TriggerStatus.CHILD_LIVE:
                # 子单还活着：只同步预留，终态由 on_child_* 处理。
                if leg.reserved_qty != keep:
                    await repo.save_trigger(
                        replace(leg, reserved_qty=keep, updated_at=now)
                    )
                continue
            if leg.status not in (TriggerStatus.ARMED, TriggerStatus.PAUSED):
                # 同一事务里状态可能刚被 on_child_fill 改成 filled/rejected：
                # 查询按 DB 里的旧状态捞出来了，这里不能回头再取消它。
                continue
            if keep == 0:
                await repo.save_trigger(
                    replace(
                        leg,
                        status=TriggerStatus.CANCELLED,
                        reserved_qty=0,
                        expires_reason="position_closed",
                        updated_at=now,
                    )
                )
            elif leg.reserved_qty != keep:
                await repo.save_trigger(
                    replace(leg, reserved_qty=keep, updated_at=now)
                )
    return covered


async def on_parent_terminal(
    repo: TradingRepository, order: Order, *, now: datetime, reason: str = "parent_terminal"
) -> None:
    """父买单撤单/废单：只取消 `pending_fill`，已 `armed` 的保护不动（§5.7）。"""
    if order.id is None:
        return
    for trigger in await repo.list_triggers_by_parent_order(order.id):
        if trigger.status is TriggerStatus.PENDING_FILL:
            await repo.save_trigger(
                replace(
                    trigger,
                    status=TriggerStatus.CANCELLED,
                    expires_reason=reason,
                    updated_at=now,
                )
            )


#: 重试也不会自愈的拒因：直接终结该腿（持仓不足要靠 `reconcile_position`/人工处理）。
TERMINAL_REJECTIONS = frozenset({"risk.insufficient_position"})


async def on_child_rejected(
    repo: TradingRepository, trigger: OrderTrigger, *, now: datetime, reason: str
) -> None:
    """子单被风控/券商拒（§5.6）。

    多数拒因是瞬时的（行情过期、停牌瞬间、价格笼子抖动），按 `MAX_PROTECTION_RETRY`
    回 `armed` 由引擎下轮重试；`TERMINAL_REJECTIONS` 里的拒因重试也不会成功，直接终结。
    `PROTECTION_FAILED` 熔断属 S6，本片只落状态。
    """
    retryable = reason not in TERMINAL_REJECTIONS
    if retryable and trigger.retry_count < MAX_PROTECTION_RETRY:
        # A1 第 17 轮 Q1：与 `on_child_terminal` 撤/废分支同一口径（第 11 轮 G11-2）
        # ——回 armed 前按余仓夹预留。本分支此前不动 `reserved_qty`：`firing` 腿不在
        # `reconcile_position` 的重算状态集合里，认领窗口内的部分成交/人工卖出从不
        # 缩本腿预留；不夹就带着「预留 > 余仓」回 armed，下一轮 `_evaluate_one` 取
        # `qty = reserved_qty or qty` 恒被 `t1.unsellable` 拦住，保护静默不出单且无
        # 状态变化可查。取数与调用方同事务：唯一生产调用方 `_fire` 的拒单回写分支
        # 已先拿到账户 advisory 并重读本腿（状态+令牌守卫），此处只读持仓行，不再
        # 取新锁。持仓行不存在时保持原样不夹（与本头 child_live 扫描「持仓行不存在
        # 的腿不在此判据」同口径）。
        position = await repo.get_position(trigger.account_id, trigger.code)
        await repo.save_trigger(
            replace(
                trigger,
                status=TriggerStatus.ARMED,
                reserved_qty=(
                    min(trigger.reserved_qty or trigger.qty, position.qty_total)
                    if position is not None
                    else trigger.reserved_qty
                ),
                child_order_id=None,
                # 业务拒单是「这一轮尝试已结束」：清键让下一轮 `_claim` 递增
                # `fire_seq` 换新键（事件 dedupe 按 fire_seq，复用会把新一轮的
                # triggered/rejected 吞掉）。
                child_idempotency_key=None,
                firing_since=None,
                triggered_at=None,
                retry_count=trigger.retry_count + 1,
                reason=reason or trigger.reason,
                updated_at=now,
            )
        )
        await resume_siblings(repo, trigger, now=now)
        return
    await repo.save_trigger(
        replace(
            trigger,
            status=TriggerStatus.REJECTED,
            firing_since=None,
            reason=reason or trigger.reason,
            updated_at=now,
        )
    )
    await resume_siblings(repo, trigger, now=now)


async def release_claim(
    repo: TradingRepository, trigger: OrderTrigger, *, now: datetime
) -> None:
    """把已认领但没下出去的腿退回 `armed`：不动 `retry_count`、不投事件。

    只给「子单撞上账户锁竞争（`account.busy`）」用（评审 324F-2R6X）：内部锁竞争
    不是业务拒单。`place_order` 在拿账户 advisory 失败时**还没有任何订单写入**，
    本轮不可能有子单，所以保留 `child_idempotency_key`、下一轮 `_claim` 复用同键
    与同 `fire_seq` 是安全的；调用方需已持账户 advisory，并在同一事务里
    `resume_siblings`——否则 OCO 兄弟腿会停在 `paused`。

    A1 第 19 轮 P1-1：回 `armed` 前按余仓夹预留（与 `on_child_terminal` /
    `on_child_rejected` 同一口径）——本腿在 `firing` 期间不在
    `reconcile_position` 的重算状态集合里，认领窗口内的部分成交/人工卖出从不缩
    本腿预留；不夹就带着「预留 > 余仓」回 `armed`，下一轮 `_evaluate_one` 取
    `qty = reserved_qty or qty` 恒被 `t1.unsellable` 拦住。调用方已持账户
    advisory 并重读了本腿行锁（`trigger_engine._release_claim` 的令牌守卫），
    此处只读持仓行、不再取新锁；持仓行不存在时保持原样不夹（同
    `on_child_rejected` 口径）。
    """
    position = await repo.get_position(trigger.account_id, trigger.code)
    await repo.save_trigger(
        replace(
            trigger,
            status=TriggerStatus.ARMED,
            reserved_qty=(
                min(trigger.reserved_qty or trigger.qty, position.qty_total)
                if position is not None
                else trigger.reserved_qty
            ),
            firing_since=None,
            triggered_at=None,
            updated_at=now,
        )
    )


async def on_child_fill(
    repo: TradingRepository,
    trigger: OrderTrigger,
    order: Order,
    *,
    now: datetime,
) -> None:
    """保护子单成交：全成 → `filled`；部分成交保持 `child_live`。

    部分成交的预留靠 `settle_fills` 同事务随后调的 `reconcile_position` 按余仓缩——
    该重算只看 `[armed, paused, child_live]`，腿仍停在 `firing` 的窗口里取不到它。
    这类残留的「预留 > 余仓」由 `_recover` 末尾的 child_live 对账扫描兜底收口
    （A1 第 11 轮 G11-2），否则下一轮评估恒被 `t1.unsellable` 拦住。
    """
    if trigger.status is not TriggerStatus.CHILD_LIVE:
        return
    if order.status is OrderStatus.FILLED:
        await repo.save_trigger(
            replace(
                trigger,
                status=TriggerStatus.FILLED,
                reserved_qty=0,
                updated_at=now,
            )
        )
    elif order.filled_qty > 0:
        await repo.save_trigger(replace(trigger, updated_at=now))


async def on_child_terminal(
    repo: TradingRepository,
    trigger: OrderTrigger,
    order: Order,
    *,
    now: datetime,
) -> None:
    """子单终态（成交/撤/废）后的保护腿流转（§5.6）。"""
    if trigger.status is not TriggerStatus.CHILD_LIVE:
        return
    if order.status is OrderStatus.FILLED:
        await repo.save_trigger(
            replace(
                trigger,
                status=TriggerStatus.FILLED,
                reserved_qty=0,
                updated_at=now,
            )
        )
        return

    # 子单撤/废：持仓还有余量就回 armed 重试，超过次数则该腿 rejected。
    position = await repo.get_position(trigger.account_id, trigger.code)
    has_position = position is not None and position.qty_total > 0
    if has_position and trigger.retry_count < MAX_PROTECTION_RETRY:
        # 回 armed 前按余仓校正预留（A1 第 11 轮 G11-2）：部分成交落在腿仍 `firing`
        # 的窗口时，`reconcile_position` 的状态集合取不到本腿，预留从没被缩过；
        # 带着「预留 > 余仓」回 armed，下一轮 `_evaluate_one` 取 `qty = reserved_qty
        # or qty` 与 `position.sellable_qty` 比，恒被 `t1.unsellable`
        # （`domain/trigger.py:269-271`）拦住——腿永久不出单，保护静默失效且无状态
        # 变化可查。本路径不经 `reconcile_position`，故在此就地校正整条腿的预留。
        reserved = trigger.reserved_qty or trigger.qty
        await repo.save_trigger(
            replace(
                trigger,
                status=TriggerStatus.ARMED,
                reserved_qty=min(reserved, position.qty_total),
                child_order_id=None,
                # 该键对应的子单已撤/废且留在 `oms_order`：不清键的话下一轮
                # place_order 幂等回放会命中这张死子单，腿永远出不去新单。
                # 清键让下一轮 `_claim` 递增 `fire_seq` 换新键。
                child_idempotency_key=None,
                firing_since=None,
                triggered_at=None,
                retry_count=trigger.retry_count + 1,
                updated_at=now,
            )
        )
        await resume_siblings(repo, trigger, now=now)
    else:
        await repo.save_trigger(
            replace(
                trigger,
                status=TriggerStatus.REJECTED,
                child_order_id=None,
                firing_since=None,
                updated_at=now,
            )
        )
        await resume_siblings(repo, trigger, now=now)


async def resume_siblings(
    repo: TradingRepository, trigger: OrderTrigger, *, now: datetime
) -> None:
    if trigger.oco_group is None:
        return
    for leg in await repo.list_triggers_by_oco_group(trigger.oco_group):
        if leg.id != trigger.id and leg.status is TriggerStatus.PAUSED:
            await repo.save_trigger(
                replace(leg, status=TriggerStatus.ARMED, updated_at=now)
            )


async def pause_siblings(
    repo: TradingRepository, trigger: OrderTrigger, *, now: datetime
) -> None:
    """任一腿进入 firing/child_live 时把兄弟腿暂停，避免双腿同时出单。"""
    if trigger.oco_group is None:
        return
    for leg in await repo.list_triggers_by_oco_group(trigger.oco_group):
        if leg.id != trigger.id and leg.status is TriggerStatus.ARMED:
            await repo.save_trigger(
                replace(leg, status=TriggerStatus.PAUSED, updated_at=now)
            )


async def cancel(
    repo: TradingRepository,
    trigger: OrderTrigger,
    *,
    now: datetime,
    oco: bool = True,
    reason: str = "manual",
) -> list[OrderTrigger]:
    """人工撤触发单；OCO 默认整组撤（§5.2）。只撤尚未出单的腿。"""
    legs = (
        await repo.list_triggers_by_oco_group(trigger.oco_group)
        if oco and trigger.oco_group is not None
        else [trigger]
    )
    cancelled: list[OrderTrigger] = []
    for leg in legs:
        if leg.status not in (
            TriggerStatus.PENDING_FILL,
            TriggerStatus.ARMED,
            TriggerStatus.PAUSED,
        ):
            continue
        fresh = replace(
            leg,
            status=TriggerStatus.CANCELLED,
            expires_reason=reason,
            updated_at=now,
        )
        await repo.save_trigger(fresh)
        cancelled.append(fresh)
    if not cancelled:
        raise NotFound("触发单已终结或不处于可撤状态", code="trigger.not_cancellable")
    return cancelled


async def cancel_group_for_parent(
    repo: TradingRepository, order: Order, *, now: datetime
) -> None:
    """撤父单时调用（语义同 `on_parent_terminal`，命名更直白）。"""
    await on_parent_terminal(repo, order, now=now, reason="parent_cancelled")


#: 退赛/结算要清掉的全部「还活着」的腿：包括已出子单的 `child_live` 与认领中的 `firing`。
LIQUIDATION_ACTIVE = (
    TriggerStatus.PENDING_FILL,
    TriggerStatus.ARMED,
    TriggerStatus.PAUSED,
    TriggerStatus.FIRING,
    TriggerStatus.CHILD_LIVE,
)

#: 批量撤销时每批取多少条；账户维度不会太多，分批只为不把 SQL 的 IN 撑爆。
LIQUIDATION_BATCH = 200


async def cancel_triggers(
    repo: TradingRepository,
    account_id: UUID,
    *,
    now: datetime,
    reason: str = "liquidation",
    code: str | None = None,
    side: Side | None = None,
) -> list[OrderTrigger]:
    """取消账户下匹配条件的 active 触发腿（§5.7 接线表 / S3 cancel_all 共用）。

    只扫描 active 状态（含 `child_live` / `firing`）：它们的子单已下出（或正在下），
    留着会让下一轮/回调把卖单再发一遍。OCO 两腿同码同向，按 `code`/`side` 过滤时
    要么两腿都命中、要么都不命中，因此天然整组取消。

    幂等：已 cancelled/filled/rejected 的不在结果里，重复调用返回空列表、不抛错
    （与 `cancel()` 的 not_cancellable 语义刻意不同）。
    """
    cancelled: list[OrderTrigger] = []
    while True:
        filters: dict[str, Any] = {
            "statuses": list(LIQUIDATION_ACTIVE),
            "limit": LIQUIDATION_BATCH,
        }
        if code is not None:
            filters["code"] = code
        if side is not None:
            filters["side"] = side
        legs = await repo.list_triggers_by_account(account_id, **filters)
        if not legs:
            return cancelled
        for leg in legs:
            fresh = replace(
                leg,
                status=TriggerStatus.CANCELLED,
                expires_reason=reason,
                reserved_qty=0,
                updated_at=now,
            )
            await repo.save_trigger(fresh)
            cancelled.append(fresh)
        # 会话 autoflush=False：不 flush 下一轮 SELECT 仍读到旧状态，会死循环。
        await repo.flush()


async def cancel_account_protections(
    repo: TradingRepository,
    account_id: UUID,
    *,
    now: datetime,
    reason: str = "liquidation",
) -> list[OrderTrigger]:
    """退赛/结算：先撤销该账户全部 active 保护腿（§5.7 接线表）。

    为什么连 `child_live` / `firing` 一起撤：它们的子单已经下出（或正在下），
    但账户马上要平仓并归档；留着会让下一轮/回调把卖单再发一遍（被
    `insufficient_position` 拒，刷 rejection 噪音）。子单本身由调用方随后的
    「撤在途委托」收掉。实现委托给 `cancel_triggers`（不带过滤条件 = 全账户）。
    """
    return await cancel_triggers(repo, account_id, now=now, reason=reason)
