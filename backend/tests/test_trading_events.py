"""交易事件回灌单测：状态 → 事件类型、载荷、去重键（不连库）。"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from uuid import uuid4

from app.shared.events.domain.catalog import is_registered, severity_of
from app.shared.events.domain.models import Severity
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side
from app.trading.application.events import (
    order_event,
    rejected_event,
    rejection_payload,
    triggered_event,
)
from app.trading.domain.models import BookLevel, BookView, Order, OrderStatus, QuoteView
from app.trading.domain.trigger import (
    ActionPrice,
    OcoRole,
    OrderTrigger,
    TriggerKind,
    TriggerStatus,
)

NOW = datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ)
ACCOUNT_ID = uuid4()
AGENT_ID = uuid4()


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


def test_order_event_carries_origin_and_trigger_linkage() -> None:
    """成交/撤单要能让 agent 分清「自己的单」和「保护子单」（执行链 §8.3）。"""
    filled = order_event(
        _order(
            status=OrderStatus.FILLED,
            filled_qty=1000,
            filled_amount=Decimal(10000),
            origin="risk_trigger",
            parent_trigger_id=42,
        ),
        as_of=NOW,
    )
    cancelled = order_event(
        _order(status=OrderStatus.CANCELLED), as_of=NOW, replaced_by_order_id=99
    )

    assert filled is not None and cancelled is not None
    assert filled.payload["origin"] == "risk_trigger"
    assert filled.payload["parent_trigger_id"] == 42
    assert cancelled.payload["origin"] == "agent"
    assert cancelled.payload["parent_trigger_id"] is None
    assert cancelled.payload["replaced_by_order_id"] == 99


def test_rejected_event_correlates_trigger_and_rejection() -> None:
    event = rejected_event(
        account_id=ACCOUNT_ID,
        agent_id=AGENT_ID,
        code="600000",
        side="sell",
        price=Decimal("9.49"),
        qty=1000,
        reason_code="risk.insufficient_position",
        message="可卖数量不足",
        as_of=NOW,
        origin="risk_trigger",
        trigger_id=42,
    )

    assert event.payload["origin"] == "risk_trigger"
    assert event.payload["trigger_id"] == 42
    assert event.payload["reject_id"] is None  # S5 落库后才有值
    assert event.payload["rejection"] == {
        "code": "risk.insufficient_position",
        "scope": "broker",  # 账户可卖量问题，不是市场不接
        "message": "可卖数量不足",
    }
    assert rejection_payload(
        reason_code="risk.insufficient_position", message="x", detail={"available": 0}
    )["detail"] == {"available": 0}


def _quote(price: str = "9.49", prev_close: str = "10.00", *, source: str = "tencent") -> QuoteView:
    return QuoteView(
        code="600000",
        name="浦发银行",
        price=Decimal(price),
        prev_close=Decimal(prev_close),
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
        as_of=NOW,
        ingested_at=NOW,
        trade_date=NOW.date(),
        source=source,
    )


def _book() -> BookView:
    return BookView(
        code="600000",
        bids=(BookLevel(price=Decimal("9.49"), qty=100),),
        asks=(BookLevel(price=Decimal("9.50"), qty=200),),
        ts=NOW,
        ingested_at=NOW,
        trade_date=NOW.date(),
    )


def _trigger(**kwargs) -> OrderTrigger:
    base = {
        "account_id": ACCOUNT_ID,
        "code": "600000",
        "side": Side.SELL,
        "kind": TriggerKind.OCO_STOP,
        "status": TriggerStatus.FIRING,
        "qty": 1000,
        "trigger_spec": {"type": "price", "op": "lte", "value": "9.50"},
        "action_spec": {"type": "market"},
        "id": 42,
        "agent_id": AGENT_ID,
        "reserved_qty": 1000,
        "oco_group": uuid4(),
        "oco_role": OcoRole.STOP,
        "fire_seq": 2,
    }
    base.update(kwargs)
    return OrderTrigger(**base)


def test_triggered_event_payload_severity_and_dedupe() -> None:
    trigger = _trigger()
    action = ActionPrice(price=Decimal("9.49"), requested=Decimal("9.49"), clamped=False)
    event = triggered_event(
        trigger=trigger,
        as_of=NOW,
        child_order_id=901,
        child_status="submitted",
        action=action,
        quote=_quote(),
        book=_book(),
        position_qty=1000,
        sellable_qty=1000,
        sibling_trigger_id=43,
    )

    assert event.type == "trading.order_triggered"
    assert is_registered(event.type)
    assert event.severity == 0  # oco_stop 是保命 P0
    assert severity_of(event.type) == 1  # 目录默认 P1
    assert event.subject_type == "stock"
    assert event.subject_id == "600000"
    assert event.dedupe_key == "trigger:42:2"
    assert event.payload["kind"] == "oco_stop"
    assert event.payload["oco_role"] == "stop"
    assert event.payload["child_order_id"] == 901
    assert event.payload["child_status"] == "submitted"
    assert event.payload["target_agent_id"] == AGENT_ID
    assert event.payload["sibling_trigger_id"] == 43
    assert event.payload["qty"] == 1000
    assert event.payload["trigger_snapshot"] == {
        "price": "9.49",
        "prev_close": "10.00",
        "change_pct": "-5.10",
        "seal_volume": None,
        "sealed": False,
        "as_of": NOW.isoformat(),
    }
    assert event.payload["action"] == {
        "type": "market",
        "price": "9.49",
        "requested_price": "9.49",
        "clamped": False,
    }
    assert event.payload["position_qty"] == 1000
    assert event.payload["sellable_qty"] == 1000
    assert event.payload["gaps"] == []


def test_triggered_event_severity_follows_kind() -> None:
    """只有止损类保命触发是 P0；止盈/条件单是 P1。"""
    stop_loss = triggered_event(
        trigger=_trigger(kind=TriggerKind.STOP_LOSS),
        as_of=NOW,
        child_order_id=1,
        child_status="submitted",
    )
    take_profit = triggered_event(
        trigger=_trigger(kind=TriggerKind.TAKE_PROFIT),
        as_of=NOW,
        child_order_id=2,
        child_status="submitted",
    )

    assert stop_loss.severity == 0
    assert take_profit.severity == 1


def test_triggered_event_dedupe_is_per_fire_attempt() -> None:
    """同一 fire_seq 的崩溃补发同键（事件中枢只投一次），换一次触发才换键。"""
    first = triggered_event(
        trigger=_trigger(), as_of=NOW, child_order_id=1, child_status="submitted"
    )
    replay = triggered_event(
        trigger=_trigger(), as_of=NOW, child_order_id=1, child_status="submitted"
    )
    next_attempt = triggered_event(
        trigger=_trigger(fire_seq=3),
        as_of=NOW,
        child_order_id=2,
        child_status="submitted",
    )

    assert first.dedupe_key == replay.dedupe_key
    assert first.dedupe_key != next_attempt.dedupe_key


def test_triggered_event_rejected_child_shape() -> None:
    event = triggered_event(
        trigger=_trigger(),
        as_of=NOW,
        child_order_id=None,
        child_status="rejected",
        rejection={"code": "risk.insufficient_position", "scope": "market"},
        gaps=["quote.unavailable"],
    )

    assert event.payload["child_status"] == "rejected"
    assert event.payload["child_order_id"] is None
    assert event.payload["rejection"] == {
        "code": "risk.insufficient_position",
        "scope": "market",
    }
    assert event.payload["gaps"] == ["quote.unavailable"]


def test_default_subscription_covers_order_triggered() -> None:
    """新 agent 默认订阅就能收到触发结果，不必只靠 order_query 轮询（§8.4）。"""
    from app.shared.events.domain.defaults import DEFAULT_SUBSCRIPTIONS

    assert "trading.order_triggered" in DEFAULT_SUBSCRIPTIONS
    assert "trading.order_filled" in DEFAULT_SUBSCRIPTIONS


# ------------------------------------------------- 行情身份（2026-12-04 串号事故）


def test_order_event_records_quote_identity() -> None:
    """成交事件必须能追回「按哪条行情成交的」，否则事后只剩一个价格。"""
    filled = order_event(
        _order(status=OrderStatus.FILLED, filled_qty=1000, filled_amount=Decimal(10000)),
        as_of=NOW,
        quote=_quote(),
    )
    plain = order_event(
        _order(status=OrderStatus.CANCELLED),
        as_of=NOW,
    )

    assert filled is not None and plain is not None
    assert filled.payload["quote"] == {
        "code": "600000",
        "source": "tencent",
        "as_of": NOW.isoformat(),
        "price": "9.49",
        "prev_close": "10.00",
    }
    assert "quote" not in plain.payload  # 没行情就不编


def test_triggered_event_records_quote_identity() -> None:
    """触发事件写喂给引擎的那条行情；崩溃恢复没有 quote 时退回触发单上次观测值。"""
    action = ActionPrice(price=Decimal("9.49"), requested=Decimal("9.49"), clamped=False)
    live = triggered_event(
        trigger=_trigger(),
        as_of=NOW,
        child_order_id=901,
        child_status="submitted",
        action=action,
        quote=_quote(),
        book=_book(),
        position_qty=1000,
        sellable_qty=1000,
    )
    recovered = triggered_event(
        trigger=_trigger(
            last_quote_code="600000",
            last_quote_source="tencent",
            last_quote_as_of=NOW,
            last_observed_price=Decimal("9.49"),
            last_quote_prev_close=Decimal("10.00"),
        ),
        as_of=NOW,
        child_order_id=901,
        child_status="submitted",
    )
    blind = triggered_event(
        trigger=_trigger(),
        as_of=NOW,
        child_order_id=901,
        child_status="submitted",
    )

    assert live.payload["quote"] == {
        "code": "600000",
        "source": "tencent",
        "as_of": NOW.isoformat(),
        "price": "9.49",
        "prev_close": "10.00",
    }
    assert recovered.payload["quote"] == {
        "code": "600000",
        "source": "tencent",
        "as_of": NOW.isoformat(),
        "price": "9.49",
        "prev_close": "10.00",
    }
    assert blind.payload["quote"] is None  # 没有观测就不假装有
