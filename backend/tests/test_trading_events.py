"""交易事件回灌单测：状态 → 事件类型、载荷、去重键（不连库）。"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from app.shared.events.domain.catalog import is_registered, severity_of
from app.shared.events.domain.models import Severity
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side
from app.trading.application.events import order_event
from app.trading.domain.models import Order, OrderStatus

NOW = datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ)


def _order(**kwargs) -> Order:
    base = {
        "account_id": 1,
        "code": "600000",
        "side": Side.BUY,
        "price": Decimal("10.00"),
        "qty": 1000,
        "id": 7,
    }
    base.update(kwargs)
    return Order(**base)


def test_submitted_order_emits_nothing() -> None:
    """下单只是排队，没有新事实——不该吵醒任何人。"""
    assert order_event(_order(), as_of=NOW) is None


def test_filled_order_maps_to_registered_p0_or_p1_event() -> None:
    order = _order(
        status=OrderStatus.FILLED,
        filled_qty=1000,
        filled_amount=Decimal("10000.00"),
    )
    event = order_event(order, as_of=NOW)

    assert event is not None
    assert event.type == "trading.order_filled"
    assert is_registered(event.type)
    assert event.severity is None  # 交给事件目录定级
    assert severity_of(event.type) == 1
    assert event.subject_id == "7"
    assert event.dedupe_key == "order:7:filled:1000"
    assert event.payload["avg_price"] == "10.0000"
    assert event.payload["filled_qty"] == 1000
    assert event.origin == "trading"


def test_partial_and_cancelled_payloads() -> None:
    partial = order_event(
        _order(status=OrderStatus.PARTIAL, filled_qty=300, filled_amount=Decimal("3000.00")),
        as_of=NOW,
    )
    cancelled = order_event(
        _order(status=OrderStatus.CANCELLED, reason="换标的"), as_of=NOW
    )

    assert partial is not None and partial.type == "trading.order_partial"
    assert partial.payload["avg_price"] == "10.0000"
    assert cancelled is not None and cancelled.type == "trading.order_cancelled"
    assert cancelled.payload["reason"] == "换标的"  # 委托自带理由
    assert "note" not in cancelled.payload  # 撤单侧理由由调用方另传
    assert cancelled.payload["avg_price"] is None  # 没成交就不编均价


def test_expired_order_maps_to_registered_event() -> None:
    """收盘废单是独立事件类型（不是撤单），agent 要能区分「被日终作废」。"""
    event = order_event(
        _order(status=OrderStatus.EXPIRED, reason="收盘废单"), as_of=NOW
    )

    assert event is not None
    assert event.type == "trading.order_expired"
    assert is_registered(event.type)
    assert int(severity_of(event.type)) == int(Severity.P2)
    assert event.payload["status"] == "expired"
    assert event.dedupe_key == "order:7:expired:0"  # _order() 的固定 id=7


def test_dedupe_key_distinguishes_progressive_fills() -> None:
    first = order_event(
        _order(status=OrderStatus.PARTIAL, filled_qty=300, filled_amount=Decimal(3000)),
        as_of=NOW,
    )
    second = order_event(
        _order(status=OrderStatus.PARTIAL, filled_qty=600, filled_amount=Decimal(6000)),
        as_of=NOW,
    )
    assert first is not None and second is not None
    assert first.dedupe_key != second.dedupe_key  # 逐档成交各发一条
