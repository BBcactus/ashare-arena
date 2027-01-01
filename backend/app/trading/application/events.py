"""交易事件回灌：成交 / 部分成交 / 撤单 / 拒单 / 条件触发 → 事件中枢。

（`docs/event-catalog.md` trading 段，执行链 §8）
这是「创建-订阅-唤醒」闭环的**第三只脚**：下单只是排队，成交由 matcher 异步完成，agent 必须
被告知结果，否则只能轮询。事件与成交写在**同一个事务**里（`TradingRepository.emit`），
所以「记了成交却没发事件」不可能发生。

事件是事实（成交价、数量、费用），不含判断——该不该加仓是 agent 的事。
"""
from __future__ import annotations

import hashlib
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.shared.events.domain.models import NewEvent
from app.trading.domain.matching import is_sealed, seal_volume
from app.trading.domain.models import BookView, Order, OrderStatus, QuoteView, Trade
from app.trading.domain.rejections import scope_of
from app.trading.domain.trigger import ActionPrice, OrderTrigger, QuoteObservation

#: 订单状态 → 事件类型（`submitted` 不发：那只是排队，没有新事实）
_STATUS_EVENTS = {
    OrderStatus.FILLED: "trading.order_filled",
    OrderStatus.PARTIAL: "trading.order_partial",
    OrderStatus.CANCELLED: "trading.order_cancelled",
    OrderStatus.EXPIRED: "trading.order_expired",
}

#: 触发即保命的两类：P0 唤醒，不能被 P2 合并掉（执行链 §8.2）
_P0_TRIGGER_KINDS = frozenset({"oco_stop", "stop_loss"})


def rejection_payload(
    *,
    reason_code: str,
    message: str,
    detail: dict | None = None,
) -> dict[str, Any]:
    """S4 的简化拒因（S5 结构化前的占位，字段只增不改）。"""
    payload: dict[str, Any] = {
        "code": reason_code,
        "scope": str(scope_of(reason_code)),
        "message": message,
    }
    if detail:
        payload["detail"] = detail
    return payload


def quote_identity(
    quote: QuoteView | None,
    *,
    fallback: OrderTrigger | None = None,
) -> dict[str, str] | None:
    """事件里的 `quote` 段：喂给引擎的那条行情的身份（code / source / as_of）。

    口径固定为这三个键 + 价格锚点，触发与成交共用同一份，不各造同义词。
    有实时行情就用它；崩溃恢复 / 撤单路径没有 quote 时退回触发单上最后一次
    观测口径（`last_quote_*`），事后复盘仍然答得出「当时是哪条行情」。
    """
    if quote is not None:
        return QuoteObservation.of(quote).to_payload()
    if fallback is None or fallback.last_quote_as_of is None:
        return None
    return {
        "code": fallback.last_quote_code,
        "source": fallback.last_quote_source,
        "as_of": fallback.last_quote_as_of.isoformat(),
        "price": (
            str(fallback.last_observed_price)
            if fallback.last_observed_price is not None
            else None
        ),
        "prev_close": (
            str(fallback.last_quote_prev_close)
            if fallback.last_quote_prev_close is not None
            else None
        ),
    }


def order_event(
    order: Order,
    *,
    as_of: datetime,
    trade: Trade | None = None,
    reason: str | None = None,
    replaced_by_order_id: int | None = None,
    quote: QuoteView | None = None,
    match_type: str | None = None,
) -> NewEvent | None:
    """把一次订单状态变化翻译成事件；不该发（未成交的排队/待撮合）返回 `None`。

    `origin` / `parent_trigger_id` 让 agent 能区分「自己下的单」和「保护子单」，
    并把子单回指触发单（执行链 §8.3）。`replaced_by_order_id` 只对改单旧单有值
    （S3 改单时由调用方传入）。
    """
    event_type = _STATUS_EVENTS.get(order.status)
    if event_type is None or order.id is None:
        return None

    avg = (
        (order.filled_amount / order.filled_qty).quantize(Decimal("0.0001"))
        if order.filled_qty and order.filled_amount
        else None
    )
    payload: dict[str, object] = {
        "order_id": order.id,
        "account_id": order.account_id,
        "code": order.code,
        "side": str(order.side),
        "status": str(order.status),
        "qty": order.qty,
        "filled_qty": order.filled_qty,
        "filled_amount": str(order.filled_amount),
        "avg_price": str(avg) if avg is not None else None,
        "limit_price": str(order.price),
        "reason": order.reason,
        "origin": order.origin,
        "parent_trigger_id": order.parent_trigger_id,
    }
    if order.status is OrderStatus.CANCELLED:
        payload["replaced_by_order_id"] = replaced_by_order_id
    if trade is not None:
        payload["last_trade"] = {
            "price": str(trade.price),
            "qty": trade.qty,
            "amount": str(trade.amount),
            "fee": str(trade.fee.total),
        }
    if reason:
        payload["note"] = reason
    if quote is not None:
        # 成交事实必须能追回「按哪条行情成交的」（2026-12-04 串号事故）
        payload["quote"] = quote_identity(quote)
    if match_type is not None:
        # 连续竞价五档吃单 vs 09:25 开盘价一次性撮合：同一订单的事件必须能区分
        payload["match_type"] = match_type

    return NewEvent(
        type=event_type,
        subject_type="order",
        subject_id=str(order.id),
        payload=payload,
        dedupe_key=f"order:{order.id}:{order.status}:{order.filled_qty}",
        origin="trading",
        as_of=as_of,
    )


def auction_settled_event(
    *,
    account_id: UUID,
    trade_date: date,
    code: str,
    open_price: Decimal | None,
    auction_volume: int | None,
    auction_amount: Decimal | None,
    status: str,
    filled_orders: int,
    filled_qty: int,
    cum_orders: int,
    cum_qty: int,
    gaps: list[str],
    source: str,
    as_of: datetime,
) -> NewEvent:
    """09:25 开盘集合竞价结算 → 事件（`docs/event-catalog.md` trading 段）。

    为什么按**账户**发而不是按票发一条：`SqlAccountAudience` 只会把带
    `payload.account_id` 的 `trading.*` 事件投给绑定该账户的 agent。按票发一条
    没有账户的广播会把全市场 agent 都叫醒（研究 §5.11.4「默认不全局广播」），
    而真正需要这条事实的，就是在这只票上挂了竞价单的账户。所以
    `(trade_date, code)` 的票级事实按账户各发一条，dedupe 也带上账户。

    `status="gap"` 表示开盘价没拿到、本轮跳过；`open_price=None`，量额为
    `None`。别把 gap 当 0 成交价。

    `settle_revision`（R2/P3-1）：结算回执的**内容版本摘要**——由回执全部可观察
    内容字段（status / 定盘价 / 竞价量额 / 价格来源 / code 级累计计数 /
    本账户本轮成交 / gap 集合）算出：`auction_daily` 被原地重采、开价串不变但
    量额或来源变化时同样换版本，agent 不会停在旧量额载荷。
    dedupe key 带上它之后：`partial→partial` 但累计计数或 gap 集合真的变了会
    换 key 重新入队（不再被同 key 的第二轮 on_conflict_do_nothing 吞掉）；
    内容完全不变的重跑仍得同 key、仍去重，agent 不会被无变化的轮次刷屏。
    用内容摘要而不是进程内轮次计数器：计数器重启归零会让「同内容重放」换 key
    破幂等，而持久化列需要迁移（本片禁止），摘要两头都稳。
    """
    revision_src = "|".join(
        [
            status,
            str(open_price),
            str(auction_volume),
            str(auction_amount),
            source,
            str(cum_orders),
            str(cum_qty),
            str(filled_orders),
            str(filled_qty),
            ";".join(sorted(gaps)),
        ]
    )
    revision = hashlib.sha1(revision_src.encode("utf-8")).hexdigest()[:12]
    return NewEvent(
        type="trading.auction_settled",
        subject_type="stock",
        subject_id=code,
        payload={
            "account_id": account_id,
            "trade_date": trade_date.isoformat(),
            "code": code,
            "open_price": str(open_price) if open_price is not None else None,
            "auction_volume": auction_volume,
            "auction_amount": (
                str(auction_amount) if auction_amount is not None else None
            ),
            "status": status,
            "filled_orders": filled_orders,
            "filled_qty": filled_qty,
            "cum_orders": cum_orders,
            "cum_qty": cum_qty,
            "gaps": list(gaps),
            "source": source,
            "as_of": as_of.isoformat(),
            "settle_revision": revision,
        },
        # dedupe 带上 status 与内容版本：状态或回执内容变了都要再叫醒一次
        # （partial 轮补结后仍 partial 时计数已变，属新事实，不能吞）。
        dedupe_key=(
            f"auction_settled:{trade_date.isoformat()}:{code}:{account_id}"
            f":{status}:{revision}"
        ),
        origin="trading",
        as_of=as_of,
    )


def rejected_event(
    *,
    account_id: UUID,
    agent_id: UUID | None,
    code: str,
    side: str,
    price: Decimal,
    qty: int,
    reason_code: str,
    message: str,
    as_of: datetime,
    detail: dict | None = None,
    origin: str = "agent",
    trigger_id: int | None = None,
    reject_id: int | None = None,
    rejection: dict | None = None,
) -> NewEvent:
    """前置风控拒单 → 事件（`docs/event-catalog.md` trading 段）。

    拒单**不入队、没有 order_id**，所以 dedupe 用 `reject:{account}:{ts}:{code}`：
    同一次下单尝试只投一条（一次尝试可能触发多条 violation，调用方只取第一条）。

    `origin` 标识这单是谁发起的（`risk_trigger` = 保护子单）；`trigger_id` 让
    `order_triggered(child_status="rejected")` 与本条能互相关联。`reject_id` /
    `rejection` 在 S5 落 `oms_order_reject` 后才有完整值，本片先给简化 dict。
    """
    return NewEvent(
        type="trading.order_rejected",
        subject_type="stock",
        subject_id=code,
        payload={
            "account_id": account_id,
            "agent_id": agent_id,
            "code": code,
            "side": side,
            "price": str(price),
            "qty": qty,
            "reason_code": reason_code,
            "scope": str(scope_of(reason_code)),
            "message": message,
            "origin": origin,
            "trigger_id": trigger_id,
            "reject_id": reject_id,
            "rejection": rejection
            or rejection_payload(
                reason_code=reason_code, message=message, detail=detail
            ),
            **({"detail": detail} if detail else {}),
            # 定向唤醒：只有下单的那个 agent 需要知道自己被拒，别吵醒别的 agent
            **({"target_agent_id": agent_id} if agent_id is not None else {}),
        },
        dedupe_key=f"reject:{account_id}:{as_of.isoformat()}:{code}",
        origin="trading",
        severity=1,  # P1：拒单要唤醒下单 agent，但不抢 P0 事故通道
        as_of=as_of,
    )


def _trigger_severity(kind: str) -> int:
    """`oco_stop`/`stop_loss` 是保命 P0，其余触发是 P1（执行链 §8.2）。"""
    return 0 if kind in _P0_TRIGGER_KINDS else 1


def _trigger_snapshot(
    trigger: OrderTrigger,
    quote: QuoteView | None,
    book: BookView | None,
) -> dict[str, Any]:
    """触发时点的行情快照；崩溃恢复没有 quote 时退化为最后一次观测值。

    `sealed` / `seal_volume` 取**卖出侧**（跌停封单），因为保护触发都是卖出：
    跌停封死时 agent 要知道「触发了但卖不出去」。
    """
    if quote is None:
        return {
            "price": (
                str(trigger.last_observed_price)
                if trigger.last_observed_price is not None
                else None
            ),
            "prev_close": None,
            "change_pct": None,
            "seal_volume": trigger.last_seal_volume,
            "sealed": None,
            "as_of": (
                trigger.last_quote_as_of.isoformat()
                if trigger.last_quote_as_of is not None
                else None
            ),
        }

    change_pct = None
    if quote.prev_close:
        change_pct = str(
            ((quote.price - quote.prev_close) / quote.prev_close * 100).quantize(
                Decimal("0.01")
            )
        )
    sealed = None
    seal_qty = None
    if book is not None:
        sealed = is_sealed(
            book,
            side=trigger.side,
            limit_up=quote.limit_up,
            limit_down=quote.limit_down,
        )
        seal_qty = seal_volume(
            book,
            side=trigger.side,
            limit_up=quote.limit_up,
            limit_down=quote.limit_down,
        )
    return {
        "price": str(quote.price),
        "prev_close": str(quote.prev_close),
        "change_pct": change_pct,
        "seal_volume": seal_qty,
        "sealed": sealed,
        "as_of": quote.as_of.isoformat(),
    }


def _action_payload(
    trigger: OrderTrigger, action: ActionPrice | None
) -> dict[str, Any]:
    return {
        "type": (trigger.action_spec or {}).get("type"),
        "price": (
            str(action.price)
            if action is not None and action.price is not None
            else None
        ),
        "requested_price": (
            str(action.requested)
            if action is not None and action.requested is not None
            else None
        ),
        "clamped": bool(action.clamped) if action is not None else False,
    }


def triggered_event(
    *,
    trigger: OrderTrigger,
    as_of: datetime,
    child_order_id: int | None,
    child_status: str,
    action: ActionPrice | None = None,
    quote: QuoteView | None = None,
    book: BookView | None = None,
    position_qty: int = 0,
    sellable_qty: int = 0,
    sibling_trigger_id: int | None = None,
    rejection: dict | None = None,
    gaps: list[str] | None = None,
) -> NewEvent:
    """条件触发结果 → `trading.order_triggered`（执行链 §8.2）。

    **在子单结果确定后发**：`child_status` 只有 `submitted` / `rejected` 两种，
    子单后续成交/撤单由 `order_filled` / `order_cancelled` 补完。dedupe 用
    `trigger:{id}:{fire_seq}`，崩溃恢复按同一 fire_seq 补发会被事件中枢去重。
    """
    kind = str(trigger.kind)
    payload: dict[str, Any] = {
        "trigger_id": trigger.id,
        "account_id": trigger.account_id,
        "agent_id": trigger.agent_id,
        "code": trigger.code,
        "side": str(trigger.side),
        "kind": kind,
        "oco_group": str(trigger.oco_group) if trigger.oco_group else None,
        "oco_role": str(trigger.oco_role) if trigger.oco_role else None,
        "trigger_spec": dict(trigger.trigger_spec or {}),
        "trigger_snapshot": _trigger_snapshot(trigger, quote, book),
        "quote": quote_identity(quote, fallback=trigger),
        "action": _action_payload(trigger, action),
        "qty": trigger.reserved_qty or trigger.qty,
        "child_order_id": child_order_id,
        "child_status": child_status,
        "rejection": rejection,
        "sibling_trigger_id": sibling_trigger_id,
        "position_qty": position_qty,
        "sellable_qty": sellable_qty,
        "gaps": list(gaps or []),
        **({"target_agent_id": trigger.agent_id} if trigger.agent_id is not None else {}),
    }
    return NewEvent(
        type="trading.order_triggered",
        subject_type="stock",
        subject_id=trigger.code,
        payload=payload,
        dedupe_key=f"trigger:{trigger.id}:{trigger.fire_seq}",
        origin="trading",
        # 目录默认 P1；保命类按 kind 覆盖为 P0（静态扫描需登记 dynamic site）
        severity=_trigger_severity(kind),
        as_of=as_of,
    )
