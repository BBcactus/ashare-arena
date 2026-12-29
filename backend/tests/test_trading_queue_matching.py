"""贴板排队撮合纯函数单测（item 209）。

覆盖 `plan_seal_queue` / `plan_order_fills` 的口径边界：入队、区间成交推进、
撤单让位、排到队首成交、开板回退、跌停对称、数据缺失时保守不成交。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side
from app.trading.domain.matching import (
    QueueState,
    is_sealed,
    plan_order_fills,
    seal_volume,
)
from app.trading.domain.models import BookLevel, BookView

NOW = datetime(2026, 11, 19, 10, 0, 0, tzinfo=CN_TZ)
TODAY = date(2026, 11, 19)
LIMIT_UP = Decimal("10.00")
LIMIT_DOWN = Decimal("9.00")


def _book(*, asks=(), bids=(), ts=NOW, trade_date=TODAY) -> BookView:
    return BookView(
        code="600000",
        bids=tuple(BookLevel(price=Decimal(p), qty=q) for p, q in bids),
        asks=tuple(BookLevel(price=Decimal(p), qty=q) for p, q in asks),
        ts=ts,
        ingested_at=ts or NOW,
        trade_date=trade_date,
        source="test",
    )


def _sealed_buy(seal: int = 5000) -> BookView:
    """一字板买侧：卖盘全空，买一挂在涨停价，封单 = 买一量。"""
    return _book(bids=[("10.00", seal)])


def _sealed_sell(seal: int = 3000) -> BookView:
    """一字板卖侧：买盘全空，卖一挂在跌停价。"""
    return _book(asks=[("9.00", seal)])


def _queued(queue_ahead: int, *, ref_volume: int, ref_seal: int) -> QueueState:
    return QueueState(
        queue_ahead=queue_ahead,
        ref_volume=ref_volume,
        ref_seal=ref_seal,
        queued_at=NOW,
    )


def _buy(book, *, state=None, volume_now=None, remaining=1000, let_ratio=0.0, **kw):
    state = state if state is not None else QueueState()
    return plan_order_fills(
        side=Side.BUY,
        limit_price=LIMIT_UP,
        remaining_qty=remaining,
        book=book,
        limit_up=LIMIT_UP,
        limit_down=LIMIT_DOWN,
        state=state,
        let_ratio=let_ratio,
        volume_now=volume_now,
        now=NOW,
        **kw,
    )


def _sell(book, *, state=None, volume_now=None, remaining=1000, let_ratio=0.0, **kw):
    state = state if state is not None else QueueState()
    return plan_order_fills(
        side=Side.SELL,
        limit_price=LIMIT_DOWN,
        remaining_qty=remaining,
        book=book,
        limit_up=LIMIT_UP,
        limit_down=LIMIT_DOWN,
        state=state,
        let_ratio=let_ratio,
        volume_now=volume_now,
        now=NOW,
        **kw,
    )


# --------------------------------------------------------------------- 贴板判定


def test_is_sealed_and_seal_volume():
    sealed = _sealed_buy(800)
    assert is_sealed(sealed, side=Side.BUY, limit_up=LIMIT_UP, limit_down=LIMIT_DOWN)
    assert seal_volume(sealed, side=Side.BUY, limit_up=LIMIT_UP, limit_down=LIMIT_DOWN) == 800

    # 还有低价卖档 = 开板
    opened = _book(asks=[("9.99", 100)], bids=[("10.00", 800)])
    assert not is_sealed(opened, side=Side.BUY, limit_up=LIMIT_UP, limit_down=LIMIT_DOWN)

    # 五档卖盘全在涨停价（一字板，腾讯盘口有时给 ask 全 = 涨停价），买一仍是涨停价
    one_word = _book(asks=[("10.00", 100)], bids=[("10.00", 800)])
    assert is_sealed(one_word, side=Side.BUY, limit_up=LIMIT_UP, limit_down=LIMIT_DOWN)
    assert seal_volume(one_word, side=Side.BUY, limit_up=LIMIT_UP, limit_down=LIMIT_DOWN) == 800

    # 卖侧对称
    sealed_sell = _sealed_sell(400)
    assert is_sealed(sealed_sell, side=Side.SELL, limit_up=LIMIT_UP, limit_down=LIMIT_DOWN)
    assert (
        seal_volume(sealed_sell, side=Side.SELL, limit_up=LIMIT_UP, limit_down=LIMIT_DOWN)
        == 400
    )


# --------------------------------------------------------------------- 入队


def test_first_sealed_round_enqueues_without_fill():
    out = _buy(_sealed_buy(5000), volume_now=1_000_000)
    assert out.sealed and out.queued
    assert out.plan.fills == ()
    assert out.plan.gaps == ("book.limit_up_queued",)
    assert out.state.queue_ahead == 5000
    assert out.state.ref_volume == 1_000_000
    assert out.state.ref_seal == 5000
    assert out.state.queued_at == NOW


def test_sealed_without_seal_volume_keeps_old_behaviour():
    """拿不到封单量（买一不在涨停价）→ 旧口径 book.limit_up，不入队不成交。"""
    book = _book(asks=[("10.00", 100)], bids=[("9.99", 500)])
    out = _buy(book, volume_now=1_000_000)
    assert out.plan.fills == ()
    assert out.plan.gaps == ("book.limit_up",)
    assert out.state.active is False


def test_queue_disabled_keeps_old_behaviour_and_clears_state():
    out = _buy(
        _sealed_buy(5000),
        state=_queued(3000, ref_volume=1_000_000, ref_seal=5000),
        volume_now=1_100_000,
        queue_enabled=False,
    )
    assert out.plan.fills == ()
    assert out.plan.gaps == ("book.limit_up",)
    assert out.state.active is False


# --------------------------------------------------------------------- 推进


def test_queue_stays_when_no_volume_and_seal_unchanged():
    out = _buy(
        _sealed_buy(5000),
        state=_queued(5000, ref_volume=1_000_000, ref_seal=5000),
        volume_now=1_000_000,
    )
    assert out.plan.fills == ()
    assert out.state.queue_ahead == 5000
    assert out.progressed == 0
    assert out.volume_delta == 0


def test_volume_consumes_queue_then_fills_when_reaching_front():
    # 前面 1000 股，区间成交 5000 股：吃掉队首 1000，剩 4000 归我方
    out = _buy(
        _sealed_buy(2000),
        state=_queued(1000, ref_volume=1_000_000, ref_seal=2000),
        volume_now=1_005_000,
        remaining=1000,
    )
    assert out.progressed == 1000
    assert out.state.queue_ahead == 0
    (fill,) = out.plan.fills
    assert fill.price == LIMIT_UP
    assert fill.qty == 1000  # min(remaining, 剩余成交量 4000)
    assert fill.amount == Decimal("10000.00")
    assert "book.limit_up_queued" in out.plan.gaps


def test_fill_capped_by_remaining_volume_when_not_enough_traded():
    # 前面 100 股，区间成交 300 → 吃掉 100，剩 200 归我方（不足本单 1000）
    out = _buy(
        _sealed_buy(100),
        state=_queued(100, ref_volume=1_000_000, ref_seal=100),
        volume_now=1_000_300,
        remaining=1000,
    )
    (fill,) = out.plan.fills
    assert fill.qty == 200
    assert out.state.queue_ahead == 0


def test_fill_never_exceeds_order_remaining_qty():
    out = _buy(
        _sealed_buy(100),
        state=_queued(100, ref_volume=1_000_000, ref_seal=100),
        volume_now=1_010_000,
        remaining=400,
    )
    (fill,) = out.plan.fills
    assert fill.qty == 400
    assert fill.amount == Decimal("4000.00")


def test_at_front_but_no_new_volume_waits():
    out = _buy(
        _sealed_buy(100),
        state=_queued(0, ref_volume=1_000_000, ref_seal=100),
        volume_now=1_000_000,
    )
    assert out.plan.fills == ()
    assert out.state.queue_ahead == 0


def test_withdraw_only_progress_respects_let_ratio():
    # 封单从 5000 掉到 3000（撤单 2000），区间成交量为 0
    state = _queued(1000, ref_volume=1_000_000, ref_seal=5000)
    book = _sealed_buy(3000)

    conservative = _buy(book, state=state, volume_now=1_000_000, let_ratio=0.0)
    assert conservative.state.queue_ahead == 1000
    assert conservative.progressed == 0
    assert conservative.plan.fills == ()

    aggressive = _buy(book, state=state, volume_now=1_000_000, let_ratio=1.0)
    assert aggressive.state.queue_ahead == 0
    assert aggressive.progressed == 1000  # 让位量 2000，被队列长度 1000 截断
    assert aggressive.plan.fills == ()  # 没有成交，排到队首也只能等

    half = _buy(book, state=state, volume_now=1_000_000, let_ratio=0.5)
    assert half.state.queue_ahead == 0
    assert half.progressed == 1000


def test_let_ratio_can_push_to_front_then_fill_with_new_volume():
    state = _queued(1000, ref_volume=1_000_000, ref_seal=5000)
    book = _sealed_buy(3000)
    out = _buy(book, state=state, volume_now=1_000_800, let_ratio=1.0, remaining=1000)
    # 让位 2000 → 队首；区间成交 800 全部给我方
    assert out.state.queue_ahead == 0
    (fill,) = out.plan.fills
    assert fill.qty == 800


def test_missing_volume_keeps_queue_and_baseline():
    out = _buy(
        _sealed_buy(4000),
        state=_queued(3000, ref_volume=1_000_000, ref_seal=5000),
        volume_now=None,
    )
    assert out.plan.fills == ()
    assert out.state.queue_ahead == 3000
    assert out.state.ref_volume == 1_000_000  # 基准不动，下一轮补齐差额
    assert out.state.ref_seal == 4000
    assert out.volume_delta is None


def test_volume_reset_rebaselines_without_progress():
    out = _buy(
        _sealed_buy(4000),
        state=_queued(3000, ref_volume=1_000_000, ref_seal=5000),
        volume_now=500,  # 换日/数据源重置
    )
    assert out.plan.fills == ()
    assert out.state.queue_ahead == 3000
    assert out.state.ref_volume == 500


def test_cash_budget_limits_queue_fill():
    out = _buy(
        _sealed_buy(100),
        state=_queued(100, ref_volume=1_000_000, ref_seal=100),
        volume_now=1_010_000,
        remaining=1000,
        cash_for_order=Decimal("105.00"),
    )
    (fill,) = out.plan.fills
    assert fill.qty < 1000
    assert fill.amount + fill.fee.total <= Decimal("105.00")
    assert "risk.cash" in out.plan.gaps


def test_sellable_qty_limits_queue_fill():
    out = _buy(
        _sealed_buy(100),
        state=_queued(100, ref_volume=1_000_000, ref_seal=100),
        volume_now=1_010_000,
        remaining=1000,
        qty_for_order=300,
    )
    (fill,) = out.plan.fills
    assert fill.qty == 300
    assert "risk.available" in out.plan.gaps


# --------------------------------------------------------------------- 开板


def test_open_board_clears_state_and_fills_from_book():
    book = _book(asks=[("9.98", 1000)], bids=[("9.97", 500)])
    out = _buy(
        book,
        state=_queued(3000, ref_volume=1_000_000, ref_seal=5000),
        volume_now=1_100_000,
    )
    assert out.queued is False
    assert out.state.active is False
    (fill,) = out.plan.fills
    assert fill.price == Decimal("9.98")
    assert fill.qty == 1000
    assert "book.limit_up_queued" not in out.plan.gaps


def test_limit_not_at_board_falls_back_to_plain_matching():
    """贴板但限价低于涨停价：不用队列，也不成交（原五档口径）。"""
    out = plan_order_fills(
        side=Side.BUY,
        limit_price=Decimal("9.90"),
        remaining_qty=1000,
        book=_sealed_buy(5000),
        limit_up=LIMIT_UP,
        limit_down=LIMIT_DOWN,
        state=_queued(3000, ref_volume=1_000_000, ref_seal=5000),
        volume_now=1_100_000,
        now=NOW,
    )
    assert out.plan.fills == ()
    assert out.plan.gaps == ("book.limit_up",)
    assert out.state.active is False


# --------------------------------------------------------------------- 跌停对称


def test_limit_down_sell_queue_is_symmetric():
    entry = _sell(_sealed_sell(3000), volume_now=800_000, remaining=1000)
    assert entry.plan.fills == ()
    assert entry.plan.gaps == ("book.limit_down_queued",)
    assert entry.state.queue_ahead == 3000

    # 前面 500 股，区间成交 1200 → 排到队首，成交 min(1000, 700)
    out = _sell(
        _sealed_sell(2500),
        state=_queued(500, ref_volume=800_000, ref_seal=3000),
        volume_now=801_200,
        remaining=1000,
    )
    (fill,) = out.plan.fills
    assert fill.price == LIMIT_DOWN
    assert fill.qty == 700
    assert out.state.queue_ahead == 0


def test_limit_down_without_seal_volume_keeps_old_gap():
    book = _book(asks=[("9.01", 500)], bids=[("9.00", 100)])  # 卖一不在跌停价
    out = _sell(book, volume_now=800_000)
    assert out.plan.fills == ()
    assert out.plan.gaps == ("book.limit_down",)
    assert out.state.active is False


def test_queue_state_is_frozen_and_immutable():
    state = _queued(1000, ref_volume=1, ref_seal=2)
    with pytest.raises(AttributeError):
        state.queue_ahead = 0  # type: ignore[misc]


def test_open_book_level_outside_limit_band_is_skipped():
    """开板后吃单也守板：涨停 10.00 的票出现 10.50 卖档，跳过该档而不是照价成交。"""
    book = _book(asks=[("9.99", 500), ("10.50", 500)], bids=[("9.98", 500)])
    out = plan_order_fills(
        side=Side.BUY,
        limit_price=Decimal("10.50"),
        remaining_qty=1000,
        book=book,
        limit_up=LIMIT_UP,
        limit_down=LIMIT_DOWN,
        now=NOW,
    )
    assert [fill.price for fill in out.plan.fills] == [Decimal("9.99")]
    assert "book.out_of_band" in out.plan.gaps
