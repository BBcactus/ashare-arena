"""触发判定与动作定价的纯函数用例（执行链 S1，`docs/design/execution-chain.md` §5.4–§5.5）。

只测 domain：`evaluate()` 的每条前置闸门（新鲜行情 / 时段 / T+1）和四类条件，
`effective_band()` 的涨跌停 ∩ 笼子口径（含创业板 8.82 那个致命例子），
`action_price()` 的 far_limit / opposite_best / clamp / limit 不 clamp。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.shared.kernel.trading_rules import Side
from app.trading.domain.models import BookLevel, BookView, QuoteView
from app.trading.domain.price_band import effective_band
from app.trading.domain.trigger import (
    ActionPrice,
    Decision,
    OrderTrigger,
    QuoteObservation,
    TriggerContext,
    TriggerKind,
    TriggerStatus,
    action_price,
    evaluate,
    record_quote_observation,
)

CN = ZoneInfo("Asia/Shanghai")
DAY = date(2026, 11, 19)


def _now(hour: int = 10, minute: int = 0) -> datetime:
    return datetime(2026, 11, 19, hour, minute, tzinfo=CN)


def _quote(
    price: str = "10.00",
    *,
    prev_close: str | None = "10.00",
    limit_up: str | None = "11.00",
    limit_down: str | None = "9.00",
    as_of: datetime | None = None,
    trade_date: date | None = DAY,
    code: str = "600000",
) -> QuoteView:
    return QuoteView(
        code=code,
        name="测试",
        price=Decimal(price),
        prev_close=Decimal(prev_close) if prev_close is not None else None,
        limit_up=Decimal(limit_up) if limit_up is not None else None,
        limit_down=Decimal(limit_down) if limit_down is not None else None,
        as_of=as_of or _now(),
        ingested_at=_now(),
        trade_date=trade_date,
        volume=1_000_000,
    )


def _book(
    bid: str = "9.99", ask: str = "10.01", *, code: str = "600000", ts: datetime | None = None
) -> BookView:
    stamp = ts or _now()
    return BookView(
        code=code,
        bids=(BookLevel(price=Decimal(bid), qty=1000),),
        asks=(BookLevel(price=Decimal(ask), qty=1000),),
        ts=stamp,
        ingested_at=stamp,
        trade_date=DAY,
        source="test",
    )


def _ctx(
    *,
    quote: QuoteView | None = None,
    book: BookView | None = None,
    can_fire: bool = True,
    sellable: int = 10_000,
    qty: int = 1000,
    now: datetime | None = None,
) -> TriggerContext:
    return TriggerContext(
        now=now or _now(),
        quote=quote if quote is not None else _quote(),
        book=book if book is not None else _book(),
        side=Side.SELL,
        can_fire=can_fire,
        sellable_qty=sellable,
        qty=qty,
    )


# ------------------------------------------------------------------ evaluate


def test_stop_loss_fires_at_or_below_level():
    spec = {"type": "price", "op": "lte", "value": "9.50"}
    assert evaluate(spec, _ctx(quote=_quote("9.50"))).action is Decision.FIRE
    assert evaluate(spec, _ctx(quote=_quote("9.49"))).action is Decision.FIRE
    waited = evaluate(spec, _ctx(quote=_quote("9.51")))
    assert waited.action is Decision.WAIT


def test_take_profit_fires_at_or_above_level():
    spec = {"type": "price", "op": "gte", "value": "11.00"}
    assert evaluate(spec, _ctx(quote=_quote("11.00"))).action is Decision.FIRE
    assert evaluate(spec, _ctx(quote=_quote("10.99"))).action is Decision.WAIT


def test_stop_loss_gap_down_fires_immediately_without_previous_sample():
    """跳空止损：只有水平条件，不需要穿过前一笔（§5.4 规则 2）。"""
    spec = {"type": "price", "op": "lte", "value": "9.50"}
    ctx = _ctx(quote=_quote("8.90"), book=_book("8.89", "8.91"))
    assert evaluate(spec, ctx).action is Decision.FIRE


def test_missing_quote_is_no_data_not_zero():
    ctx = TriggerContext(now=_now(), quote=None, book=None, qty=100)
    decision = evaluate({"type": "price", "op": "lte", "value": "9.5"}, ctx)
    assert decision.action is Decision.NO_DATA
    assert decision.reason == "quote.missing"


def test_stale_quote_blocks():
    ctx = _ctx(quote=_quote(as_of=_now() - timedelta(seconds=61)))
    decision = evaluate({"type": "price", "op": "lte", "value": "9.5"}, ctx)
    assert decision.action is Decision.BLOCK
    assert decision.reason == "quote.stale"


def test_quote_from_yesterday_blocks():
    ctx = _ctx(quote=_quote(trade_date=date(2026, 11, 18)))
    decision = evaluate({"type": "price", "op": "lte", "value": "9.5"}, ctx)
    assert decision.reason == "quote.not_today"


def test_auction_quote_and_book_with_matching_timestamps_can_fire():
    auction = _now(9, 26)
    ctx = _ctx(quote=_quote("9.50", as_of=auction), book=_book(ts=auction), now=auction)
    decision = evaluate({"type": "price", "op": "lte", "value": "9.50"}, ctx)
    assert decision.action is Decision.FIRE


def test_auction_book_from_another_request_blocks_trigger():
    """竞价窗口里价格与盘口时间戳差 >2s：宁可这一轮不触发，也不按拼出来的行情下单。"""
    auction = _now(9, 26)
    ctx = _ctx(quote=_quote("9.50", as_of=auction), book=_book(ts=_now(9, 30)), now=auction)
    decision = evaluate({"type": "price", "op": "lte", "value": "9.50"}, ctx)
    assert decision.action is Decision.NO_DATA
    assert decision.reason == "quote.book_skew"


def test_session_closed_blocks():
    decision = evaluate(
        {"type": "price", "op": "lte", "value": "9.5"},
        _ctx(can_fire=False, quote=_quote("9.00")),
    )
    assert decision.action is Decision.BLOCK
    assert decision.reason == "session.closed"


def test_t1_unsellable_blocks_without_firing():
    """T+1：可卖不足就不动，不拒单、不成交，等 roll_t1 后下一轮（§5.1.5）。"""
    decision = evaluate(
        {"type": "price", "op": "lte", "value": "9.5"},
        _ctx(quote=_quote("9.00"), sellable=0, qty=1000),
    )
    assert decision.action is Decision.BLOCK
    assert decision.reason == "t1.unsellable"
    # 部分可卖也不够整笔：仍按整笔拦
    assert evaluate(
        {"type": "price", "op": "lte", "value": "9.5"},
        _ctx(quote=_quote("9.00"), sellable=999, qty=1000),
    ).reason == "t1.unsellable"
    assert evaluate(
        {"type": "price", "op": "lte", "value": "9.5"},
        _ctx(quote=_quote("9.00"), sellable=1000, qty=1000),
    ).action is Decision.FIRE


def test_change_pct_uses_prev_close():
    spec = {"type": "change_pct", "op": "lte", "value": "-5"}
    assert evaluate(spec, _ctx(quote=_quote("9.49"))).action is Decision.FIRE
    assert evaluate(spec, _ctx(quote=_quote("9.51"))).action is Decision.WAIT
    missing = evaluate(spec, _ctx(quote=_quote("9.49", prev_close=None)))
    assert missing.action is Decision.NO_DATA
    assert missing.reason == "quote.no_prev_close"


def test_time_trigger():
    spec = {"type": "time", "at": "10:00:00"}
    assert evaluate(spec, _ctx(now=_now(10, 0))).action is Decision.FIRE
    assert evaluate(spec, _ctx(now=_now(9, 59))).action is Decision.WAIT


def test_seal_volume_requires_limit_and_book():
    spec = {"type": "seal_volume", "level": "bid", "op": "lte", "value": "2000"}
    sealed = _quote("11.00", limit_up="11.00")
    assert evaluate(spec, _ctx(quote=sealed, book=_book("11.00", "11.01"))).action is (
        Decision.FIRE
    )
    not_sealed = evaluate(spec, _ctx(quote=_quote("10.50"), book=_book("10.49", "10.51")))
    assert not_sealed.action is Decision.WAIT
    no_book = evaluate(
        spec,
        TriggerContext(now=_now(), quote=sealed, book=None, qty=100, sellable_qty=1000),
    )
    assert no_book.action is Decision.NO_DATA
    assert no_book.reason == "book.missing"


def test_unknown_spec_is_no_data():
    decision = evaluate({"type": "nope"}, _ctx())
    assert decision.action is Decision.NO_DATA
    assert decision.reason == "trigger.invalid_spec"


# -------------------------------------------------------------- effective_band


def test_main_board_has_no_cage():
    quote = _quote("10.00", limit_up="11.00", limit_down="9.00")
    band = effective_band("600000", Side.SELL, quote, _book())
    assert band.effective_lo == Decimal("9.00")
    assert band.effective_hi == Decimal("11.00")
    assert band.basis == "limit"


def test_gem_far_limit_is_cage_floor_not_limit_down():
    """创业板致命例：昨收 10、跌停 8、买一 9 → 有效下沿 8.82，不是 8.00。"""
    quote = _quote(
        "9.00", prev_close="10.00", limit_up="12.00", limit_down="8.00", code="300001"
    )
    book = _book("9.00", "9.01", code="300001")
    band = effective_band("300001", Side.SELL, quote, book)
    assert band.cage_lo == Decimal("8.82")
    assert band.effective_lo == Decimal("8.82")
    assert band.effective_hi == Decimal("12.00")


def test_gem_buy_side_uses_tighter_upper():
    quote = _quote("10.00", prev_close="10.00", limit_up="12.00", limit_down="8.00")
    book = _book("9.99", "10.00")
    band = effective_band("300001", Side.BUY, quote, book)
    # 买基准 ask1=10.00，上沿 10.20 比涨停 12.00 更紧
    assert band.effective_hi == Decimal("10.20")


def test_star_board_is_caged_too():
    quote = _quote("50.00", prev_close="50.00", limit_up="60.00", limit_down="40.00")
    book = _book("49.99", "50.01", code="688001")
    band = effective_band("688001", Side.SELL, quote, book)
    assert band.cage_lo == Decimal("48.99")
    assert band.effective_lo == Decimal("48.99")


def test_missing_prev_close_reports_gap():
    quote = _quote("10.00", prev_close=None, limit_up=None, limit_down=None)
    band = effective_band("300001", Side.SELL, quote, _book())
    assert "quote.no_prev_close" in band.gaps
    # 笼子基准还能退回买一，所以区间仍算得出来，但缺昨收这件事必须报出来
    assert band.effective_lo == Decimal("9.79")


# --------------------------------------------------------------- action_price


def _band_ctx(code: str = "600000"):
    quote = _quote("10.00", code=code)
    book = _book(code=code)
    return quote, book


def test_far_limit_sell_uses_effective_lo():
    quote, book = _band_ctx()
    result = action_price({"type": "far_limit"}, Side.SELL, "600000", quote, book)
    assert isinstance(result, ActionPrice)
    assert result.price == Decimal("9.00")
    assert result.clamped is False


def test_far_limit_uses_cage_floor_on_gem():
    quote = _quote(
        "9.00", prev_close="10.00", limit_up="12.00", limit_down="8.00", code="300001"
    )
    book = _book("9.00", "9.01", code="300001")
    result = action_price({"type": "far_limit"}, Side.SELL, "300001", quote, book)
    assert result.price == Decimal("8.82")
    assert result.price != quote.limit_down


def test_opposite_best_sell_uses_bid1():
    quote, book = _band_ctx()
    result = action_price({"type": "opposite_best"}, Side.SELL, "600000", quote, book)
    assert result.price == Decimal("9.99")


def test_opposite_best_buffer_moves_price():
    quote, book = _band_ctx()
    result = action_price(
        {"type": "opposite_best", "buffer_bps": "100"}, Side.SELL, "600000", quote, book
    )
    assert result.price == Decimal("9.89")


def test_limit_action_is_not_clamped():
    quote, book = _band_ctx()
    # 10.80 高于买侧有效上沿也照报，交给下单闸门拒（limit 是用户明确指定）
    result = action_price(
        {"type": "limit", "price": "10.80"}, Side.SELL, "600000", quote, book
    )
    assert result.price == Decimal("10.80")
    assert result.clamped is False


def test_non_limit_action_is_clamped_into_band():
    quote, book = _band_ctx()
    result = action_price(
        {"type": "limit", "price": "99.00"}, Side.SELL, "600000", quote, book
    )
    # limit 不 clamp → 99 原样交给风控
    assert result.price == Decimal("99.00")
    # own_best 卖 ask1=10.01 在带内，不 clamp
    own = action_price({"type": "own_best"}, Side.SELL, "600000", quote, book)
    assert own.price == Decimal("10.01")
    assert own.clamped is False


def test_action_price_without_band_reports_unavailable():
    quote = QuoteView(
        code="300001",
        name="测试",
        price=None,
        prev_close=None,
        limit_up=None,
        limit_down=None,
        as_of=_now(),
        ingested_at=_now(),
        trade_date=DAY,
        volume=0,
    )
    empty = BookView(
        code="300001",
        bids=(),
        asks=(),
        ts=_now(),
        ingested_at=_now(),
        trade_date=DAY,
        source="test",
    )
    result = action_price({"type": "far_limit"}, Side.SELL, "300001", quote, empty)
    assert result.price is None
    assert result.block_reason == "price_band.unavailable"


def test_action_price_unknown_action():
    quote, book = _band_ctx()
    result = action_price({"type": "wat"}, Side.SELL, "600000", quote, book)
    assert result.price is None
    assert result.block_reason == "trigger.invalid_action"


def test_opposite_best_extreme_buffer_bps_blocks_instead_of_raising():
    """历史数据里已有超界 buffer_bps：返回阻断原因，让引擎写 last_block_reason。"""
    quote, book = _band_ctx()
    result = action_price(
        {"type": "opposite_best", "buffer_bps": "1e100"}, Side.SELL, "600000", quote, book
    )
    assert result.price is None
    assert result.requested is not None
    assert result.block_reason == "trigger.price_invalid"


def test_limit_action_unrepresentable_price_blocks_instead_of_raising():
    quote, book = _band_ctx()
    result = action_price(
        {"type": "limit", "price": "1e100"}, Side.SELL, "600000", quote, book
    )
    assert result.price is None
    assert result.block_reason == "trigger.price_invalid"


def test_record_quote_observation_keeps_identity_with_price():
    """串号事故复盘口径：价格 / 时点 / code / source / 昨收必须同一次落。

    只落 `last_observed_price` 的先例让 2026-12-04 那次查不出「9.99 是谁的行情」。
    """
    trigger = OrderTrigger(
        account_id=uuid4(),
        code="600459",
        side=Side.SELL,
        kind=TriggerKind.STOP_LOSS,
        status=TriggerStatus.ARMED,
        qty=100,
        trigger_spec={"type": "price", "op": "lte", "value": "10.00"},
        action_spec={"type": "market"},
    )
    quote = _quote("9.99", prev_close="11.10", code="600601")

    record_quote_observation(trigger, QuoteObservation.of(quote))

    assert trigger.last_observed_price == Decimal("9.99")
    assert trigger.last_quote_as_of == quote.as_of
    assert trigger.last_quote_code == "600601"  # 事故里真正被撮的是这只
    assert trigger.last_quote_source == ""
    assert trigger.last_quote_prev_close == Decimal("11.10")


def test_quote_observation_payload_is_code_source_as_of():
    """事件里的 quote 段口径固定，不各造同义词（docs/event-catalog.md）。"""
    payload = QuoteObservation.of(_quote("9.99", prev_close="11.10")).to_payload()

    assert payload == {
        "code": "600000",
        "source": "",
        "as_of": _now().isoformat(),
        "price": "9.99",
        "prev_close": "11.10",
    }
