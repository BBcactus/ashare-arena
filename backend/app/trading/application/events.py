"""交易事件回灌：成交 / 部分成交 / 撤单 → 事件中枢（`docs/event-catalog.md` trading 段）。

这是「创建-订阅-唤醒」闭环的**第三只脚**：下单只是排队，成交由 matcher 异步完成，agent 必须
被告知结果，否则只能轮询。事件与成交写在**同一个事务**里（`TradingRepository.emit`），
所以「记了成交却没发事件」不可能发生。

事件是事实（成交价、数量、费用），不含判断——该不该加仓是 agent 的事。
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from app.shared.events.domain.models import NewEvent
from app.trading.domain.models import Order, OrderStatus, Trade

#: 订单状态 → 事件类型（`submitted` 不发：那只是排队，没有新事实）
_STATUS_EVENTS = {
    OrderStatus.FILLED: "trading.order_filled",
    OrderStatus.PARTIAL: "trading.order_partial",
    OrderStatus.CANCELLED: "trading.order_cancelled",
    OrderStatus.EXPIRED: "trading.order_expired",
}


def order_event(
    order: Order,
    *,
    as_of: datetime,
    trade: Trade | None = None,
    reason: str | None = None,
) -> NewEvent | None:
    """把一次订单状态变化翻译成事件；不该发（未成交的排队/待撮合）返回 `None`。"""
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
    }
    if trade is not None:
        payload["last_trade"] = {
            "price": str(trade.price),
            "qty": trade.qty,
            "amount": str(trade.amount),
            "fee": str(trade.fee.total),
        }
    if reason:
        payload["note"] = reason

    return NewEvent(
        type=event_type,
        subject_type="order",
        subject_id=str(order.id),
        payload=payload,
        dedupe_key=f"order:{order.id}:{order.status}:{order.filled_qty}",
        origin="trading",
        as_of=as_of,
    )
