"""触发单实体（保护单 / 条件单的意图，`docs/design/execution-chain.md` §4.1）。

> 触发单是**独立生命周期**：未触发的意图不塞进 `oms_order`，只有真正下出的子单才是委托。
> 本模块只放实体与枚举；触发判定、认领、状态流转属于 PR-3 的引擎（S1 核心）。

字段口径：
- `qty` 是计划量，`reserved_qty` 是当前有效量（OCO 两腿共享，查询时按组去重不叠加）；
- `status` 是触发单自己的状态，不是 `OrderStatus`；子单状态看 `child_order_id`；
- `trigger_spec` / `action_spec` 是条件与动作 DSL，本片只做 JSONB 落库，不解释。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any
from uuid import UUID

from app.shared.kernel.trading_rules import Side, round_price
from app.trading.domain.models import BookView, QuoteView
from app.trading.domain.price_band import QuoteLike, effective_band
from app.trading.domain.quote_consistency import auction_quote_book_skew_gap

#: 条件 DSL（价格/封单量/时间等，PR-3 解析）
TriggerSpec = dict[str, Any]
#: 动作 DSL（下子单的方向/价格形式/数量，PR-3 解析）
ActionSpec = dict[str, Any]


class TriggerKind(StrEnum):
    """触发单种类。OCO 两腿分别用 `oco_stop` / `oco_profit`。"""

    STOP_LOSS = "stop_loss"
    TAKE_PROFIT = "take_profit"
    OCO_STOP = "oco_stop"
    OCO_PROFIT = "oco_profit"
    CONDITIONAL = "conditional"


class TriggerStatus(StrEnum):
    """触发单状态。`rejected` 是触发单终态，与订单状态无关（订单没有 rejected）。"""

    PENDING_FILL = "pending_fill"
    ARMED = "armed"
    PAUSED = "paused"
    FIRING = "firing"
    CHILD_LIVE = "child_live"
    FILLED = "filled"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    REJECTED = "rejected"


class OcoRole(StrEnum):
    """OCO 组内的腿。"""

    STOP = "stop"
    PROFIT = "profit"


@dataclass(slots=True)
class OrderTrigger:
    """一条触发单（`oms_order_trigger` 的领域形态）。

    只做数据载体：仓储负责读写映射，业务状态流转由 PR-3 的引擎驱动。
    """

    account_id: UUID
    code: str
    side: Side
    kind: TriggerKind
    status: TriggerStatus
    qty: int
    trigger_spec: TriggerSpec
    action_spec: ActionSpec
    id: int | None = None
    agent_id: UUID | None = None
    reserved_qty: int = 0
    oco_group: UUID | None = None
    oco_role: OcoRole | None = None
    parent_order_id: int | None = None
    child_order_id: int | None = None
    child_idempotency_key: str | None = None
    fire_seq: int = 0
    last_observed_price: Decimal | None = None
    last_seal_volume: int | None = None
    last_quote_as_of: datetime | None = None
    #: 上一轮观测用的那条行情是谁的、谁给的、昨收多少——串号事故后复盘的口径。
    #: 只有 as_of 时说不出「这是 600601 的行情」，正是 2026-12-04 那次查不下去的原因。
    last_quote_code: str | None = None
    last_quote_source: str | None = None
    last_quote_prev_close: Decimal | None = None
    armed_at: datetime | None = None
    triggered_at: datetime | None = None
    firing_since: datetime | None = None
    valid_until: datetime | None = None
    expires_reason: str | None = None
    last_block_reason: str | None = None
    last_block_at: datetime | None = None
    retry_count: int = 0
    reason: str = ""
    trace_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


# --------------------------------------------------------------------------- 行情身份
#
# 2026-12-04 09:26 的事故：拿 600601 的行情当 600459 用，按 9.99 成交。事后查
# `oms_order_trigger` 只有 `last_quote_as_of`——知道「哪一刻的行情」，说不出
# 「谁的、谁给的行情」，09:24–09:28 又没有 quote_tick 落库，等于无法复原。
# 观测口径统一由这里写：价格 / 时点 / 身份三样同一次落，避免只落一半。


@dataclass(frozen=True, slots=True)
class QuoteObservation:
    """一次评估真正用到的那条行情的身份与关键价格。"""

    code: str
    source: str
    price: Decimal
    prev_close: Decimal
    as_of: datetime

    @classmethod
    def of(cls, quote: QuoteView) -> QuoteObservation:
        return cls(
            code=quote.code,
            source=quote.source,
            price=quote.price,
            prev_close=quote.prev_close,
            as_of=quote.as_of,
        )

    def to_payload(self) -> dict[str, str]:
        """事件里的 `quote` 段：口径固定为 (code, source, as_of) + 价格锚点。"""
        return {
            "code": self.code,
            "source": self.source,
            "as_of": self.as_of.isoformat(),
            "price": str(self.price),
            "prev_close": str(self.prev_close),
        }


def record_quote_observation(trigger: OrderTrigger, quote: QuoteObservation) -> None:
    """把「本轮用的是哪条行情」写进触发单（观察与认领共用，只此一处赋值）。"""
    trigger.last_observed_price = quote.price
    trigger.last_quote_as_of = quote.as_of
    trigger.last_quote_code = quote.code
    trigger.last_quote_source = quote.source
    trigger.last_quote_prev_close = quote.prev_close


# --------------------------------------------------------------------------- 条件判定
#
# `trigger_spec` 结构（S1 只用到 `price`，其余是 §5.4 九条规则的统一载体）：
#   {"type": "price",       "op": "lte"|"gte", "value": "9.50"}
#   {"type": "seal_volume", "level": "bid"|"ask", "op": "lte"|"gte", "value": 1000000}
#   {"type": "time",        "at": "14:50:00"}
#   {"type": "change_pct",  "op": "lte"|"gte", "value": -5.0}
#
# 止损 = price/lte，止盈 = price/gte。pct 口径在激活时解析成绝对值后写回
# `value`，并保留 `pct` 与 `resolved_at` 便于审计。


@dataclass(frozen=True, slots=True)
class TriggerContext:
    """一次评估所需的全部只读事实（不含仓储/时钟依赖，便于单测）。"""

    now: datetime
    quote: QuoteLike | None
    book: BookView | None
    #: 上一轮观察到的价格 / 封单量（cross_* 条件用；本片 level 条件不依赖它）
    prev_observed: Decimal | None = None
    prev_seal: int | None = None
    position_qty: int = 0
    sellable_qty: int = 0
    #: 本次触发需要卖出的数量（OCO 取 reserved_qty）
    qty: int = 0
    side: Side = Side.SELL
    #: 是否处于可 fire 的连续竞价时段（09:30–11:30 / 13:00–14:57）
    can_fire: bool = True
    quote_max_age: float = 60.0
    #: 开盘竞价窗口内 quote.as_of 与五档 ts 的最大允许差（秒）；超过不触发。
    book_skew_max_seconds: float = 2.0


class Decision(StrEnum):
    FIRE = "fire"
    WAIT = "wait"
    BLOCK = "block"
    NO_DATA = "no_data"


@dataclass(frozen=True, slots=True)
class TriggerDecision:
    """评估结果：只有 `fire` 会进入认领；`reason` 是稳定的机器码。"""

    action: Decision
    reason: str = ""

    @property
    def fire(self) -> bool:
        return self.action is Decision.FIRE

    @property
    def blocked(self) -> bool:
        return self.action is Decision.BLOCK


def _no_data(reason: str) -> TriggerDecision:
    return TriggerDecision(Decision.NO_DATA, reason)


def _block(reason: str) -> TriggerDecision:
    return TriggerDecision(Decision.BLOCK, reason)


def _wait() -> TriggerDecision:
    return TriggerDecision(Decision.WAIT)


def _fire() -> TriggerDecision:
    return TriggerDecision(Decision.FIRE)


def _dec(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except Exception:  # noqa: BLE001 - DSL 来自持久化 JSONB，非法值按缺数据处理
        return None
    return parsed if parsed.is_finite() else None


def _compare(*, op: str, left: Decimal, right: Decimal) -> bool | None:
    if op == "lte":
        return left <= right
    if op == "gte":
        return left >= right
    return None


def _session_of(now: datetime) -> time:
    return now.timetz().replace(tzinfo=None)


def evaluate(spec: TriggerSpec, ctx: TriggerContext) -> TriggerDecision:
    """按 `docs/design/execution-chain.md` §5.4 判定一条触发单。

    顺序有语义：先确认行情可用且新鲜，再看时段，再看 T+1（卖不掉就不必谈价格），
    最后才判断条件。任一前置不满足都返回 `block`/`no_data`，绝不误触发。
    """
    quote = ctx.quote
    if quote is None or quote.as_of is None:
        return _no_data("quote.missing")
    if quote.trade_date is None:
        return _no_data("quote.missing")
    if quote.trade_date != ctx.now.date():
        return _block("quote.not_today")
    age = (ctx.now - quote.as_of).total_seconds()
    if age > ctx.quote_max_age:
        return _block("quote.stale")
    if not ctx.can_fire:
        return _block("session.closed")
    if ctx.side is Side.SELL and ctx.sellable_qty < ctx.qty:
        # T+1：当日买入不可卖。不拒单、不成交，roll_t1 后下一轮重新评估。
        return _block("t1.unsellable")

    # 开盘竞价窗口：价格与盘口来自两次独立取数，时间戳对不上就不触发。
    # 事故里 600459 的价格与 600601 的盘口被拼在一起，成交价才落在板外。
    skew_gap = auction_quote_book_skew_gap(
        quote_as_of=quote.as_of,
        book=ctx.book,
        now=ctx.now,
        max_skew_seconds=ctx.book_skew_max_seconds,
    )
    if skew_gap is not None:
        return _no_data(skew_gap)

    kind = str(spec.get("type") or "")

    if kind == "price":
        price = quote.price
        if price is None or price <= 0:
            return _no_data("quote.price_missing")
        value = _dec(spec.get("value"))
        if value is None:
            return _no_data("trigger.invalid_spec")
        hit = _compare(op=str(spec.get("op") or "lte"), left=price, right=value)
        if hit is None:
            return _no_data("trigger.invalid_spec")
        return _fire() if hit else _wait()

    if kind == "change_pct":
        price = quote.price
        prev_close = quote.prev_close
        if price is None or price <= 0 or prev_close is None or prev_close <= 0:
            return _no_data("quote.no_prev_close")
        pct = (price - prev_close) / prev_close * Decimal(100)
        value = _dec(spec.get("value"))
        if value is None:
            return _no_data("trigger.invalid_spec")
        hit = _compare(op=str(spec.get("op") or "lte"), left=pct, right=value)
        if hit is None:
            return _no_data("trigger.invalid_spec")
        return _fire() if hit else _wait()

    if kind == "seal_volume":
        book = ctx.book
        if book is None:
            return _no_data("book.missing")
        level = str(spec.get("level") or "bid")
        if level == "ask":
            if quote.limit_down is None:
                return _no_data("quote.no_limit")
            if quote.price is None or quote.price > quote.limit_down:
                return _wait()  # 未封跌停
            seal = book.asks[0].qty if book.asks else None
        else:
            if quote.limit_up is None:
                return _no_data("quote.no_limit")
            if quote.price is None or quote.price < quote.limit_up:
                return _wait()  # 未封涨停
            seal = book.bids[0].qty if book.bids else None
        if seal is None:
            return _no_data("book.seal_missing")
        value = _dec(spec.get("value"))
        if value is None:
            return _no_data("trigger.invalid_spec")
        hit = _compare(op=str(spec.get("op") or "lte"), left=Decimal(seal), right=value)
        if hit is None:
            return _no_data("trigger.invalid_spec")
        return _fire() if hit else _wait()

    if kind == "time":
        raw = str(spec.get("at") or "")
        try:
            at = time.fromisoformat(raw)
        except ValueError:
            return _no_data("trigger.invalid_spec")
        return _fire() if _session_of(ctx.now) >= at else _wait()

    return _no_data("trigger.invalid_spec")


# --------------------------------------------------------------------------- 动作定价


@dataclass(frozen=True, slots=True)
class ActionPrice:
    """动作价格计算的结果；`block_reason` 非空时 `price` 必为 `None`。"""

    price: Decimal | None
    requested: Decimal | None
    clamped: bool
    block_reason: str | None = None


def _sell_or_buy(side: Side, sell: Decimal | None, buy: Decimal | None) -> Decimal | None:
    return sell if side is Side.SELL else buy


def action_price(
    action: ActionSpec,
    side: Side,
    code: str,
    quote: QuoteLike,
    book: BookView,
) -> ActionPrice:
    """把动作 DSL 解析成实际限价（§5.5）。

    - `far_limit`：买有效上沿 / 卖有效下沿——**卖单必须是 `effective_lo`**，
      不是 `limit_down`（创业板笼子下沿可能高于跌停，报跌停会被风控拒掉）。
    - `opposite_best`：卖取 bid1、买取 ask1，可选 `buffer_bps` 让价。
    - `own_best`：卖取 ask1、买取 bid1。
    - `limit`：用户给定价格，不 clamp（越界交给 place_order 按同一 price_band 拒）。
    """
    kind = str(action.get("type") or "far_limit")
    band = effective_band(code, side, quote, book)

    if kind == "limit":
        requested = _dec(action.get("price"))
        if requested is None or requested <= 0:
            return ActionPrice(None, None, False, "trigger.invalid_action")
        try:
            price = round_price(requested)
        except (InvalidOperation, ArithmeticError, ValueError):
            # 历史数据里可能已有超出可表示范围的限价；返回阻断原因让引擎写
            # `last_block_reason`，不要每轮抛异常（agent 看不到信号）。
            return ActionPrice(None, requested, False, "trigger.price_invalid")
        return ActionPrice(price, requested, False)

    if kind == "far_limit":
        requested = _sell_or_buy(side, band.effective_lo, band.effective_hi)
        if requested is None or requested <= 0:
            return ActionPrice(None, None, False, "price_band.unavailable")
    elif kind == "opposite_best":
        requested = _sell_or_buy(
            side,
            book.bid1,
            book.ask1,
        )
        if requested is None or requested <= 0:
            return ActionPrice(None, None, False, "quote.missing")
        bps = _dec(action.get("buffer_bps")) or Decimal(0)
        # 让价 = 更容易成交：卖价往下让、买价往上让
        requested = requested * (
            Decimal(1) - bps / Decimal(10000)
            if side is Side.SELL
            else Decimal(1) + bps / Decimal(10000)
        )
    elif kind == "own_best":
        requested = _sell_or_buy(
            side,
            book.ask1,
            book.bid1,
        )
        if requested is None or requested <= 0:
            return ActionPrice(None, None, False, "quote.missing")
    else:
        return ActionPrice(None, None, False, "trigger.invalid_action")

    try:
        price = round_price(requested)
    except (InvalidOperation, ArithmeticError, ValueError):
        return ActionPrice(None, requested, False, "trigger.price_invalid")
    clamped = False
    if band.effective_lo is not None and price < band.effective_lo:
        price, clamped = band.effective_lo, True
    if band.effective_hi is not None and price > band.effective_hi:
        price, clamped = band.effective_hi, True
    return ActionPrice(price, requested, clamped)
