"""贴板成交概率模型单测（item 209 追加，owner 2026-11-25）。

覆盖：特征 → 概率的单调分档与夹逼、特征缺失退化、稳定哈希抽样的可复现性，
以及 `plan_seal_queue` 里「队首被概率挡下」不成交但不丢队列位置的语义。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side
from app.trading.domain.fill_probability import (
    FillFeatures,
    bernoulli_uniform,
    estimate_fill_probability,
)
from app.trading.domain.matching import QueueState, plan_seal_queue
from app.trading.domain.models import BookLevel, BookView

NOW = datetime(2026, 11, 19, 10, 0, 0, tzinfo=CN_TZ)
TODAY = date(2026, 11, 19)
LIMIT_UP = Decimal("10.00")


def _sealed_book(seal: int = 5000, *, ts=NOW) -> BookView:
    return BookView(
        code="600000",
        bids=(BookLevel(price=LIMIT_UP, qty=seal),),
        asks=(),
        ts=ts,
        ingested_at=ts,
        trade_date=TODAY,
        source="test",
    )


def _queued(*, queue_ahead: int = 0, ref_volume: int = 1_000_000, ref_seal: int = 5000):
    return QueueState(
        queue_ahead=queue_ahead,
        ref_volume=ref_volume,
        ref_seal=ref_seal,
        queued_at=NOW,
    )


# --------------------------------------------------------------- 概率映射


def test_missing_seal_ratio_degrades_to_deterministic_queue() -> None:
    """拿不到封单额/流通市值 → 不给概率（撮合按确定性队列走，不瞎猜）。"""
    assert estimate_fill_probability(FillFeatures()) is None
    assert estimate_fill_probability(FillFeatures(sealed_minutes=30, break_count=0)) is None


def test_seal_ratio_buckets_are_monotonic() -> None:
    thin = estimate_fill_probability(FillFeatures(seal_ratio=0.005))
    medium = estimate_fill_probability(FillFeatures(seal_ratio=0.02))
    thick = estimate_fill_probability(FillFeatures(seal_ratio=0.05))
    deep = estimate_fill_probability(FillFeatures(seal_ratio=0.2))
    assert thin == 0.35
    assert medium == 0.08
    assert thick == 0.03
    assert deep == 0.02
    assert thin > medium > thick > deep


def test_long_seal_and_no_break_lowers_probability() -> None:
    short = FillFeatures(seal_ratio=0.02, sealed_minutes=10)
    long = FillFeatures(seal_ratio=0.02, sealed_minutes=150)
    assert estimate_fill_probability(long) < estimate_fill_probability(short)


def test_breaks_raise_probability() -> None:
    calm = FillFeatures(seal_ratio=0.02, break_count=0)
    broken = FillFeatures(seal_ratio=0.02, break_count=1)
    smashed = FillFeatures(seal_ratio=0.02, break_count=3)
    assert estimate_fill_probability(broken) > estimate_fill_probability(calm)
    assert estimate_fill_probability(smashed) > estimate_fill_probability(broken)


def test_seal_at_daily_peak_and_tail_close_adjust_both_ways() -> None:
    base = FillFeatures(seal_ratio=0.02)
    at_peak = FillFeatures(seal_ratio=0.02, seal_qty_rank=0.95)
    into_close = FillFeatures(seal_ratio=0.02, minutes_to_close=10)
    assert estimate_fill_probability(at_peak) < estimate_fill_probability(base)
    assert estimate_fill_probability(into_close) > estimate_fill_probability(base)


def test_probability_is_clamped() -> None:
    """极端特征也不能给到 0（永不成交）或 1（保证成交）。"""
    hardest = FillFeatures(
        seal_ratio=0.5,
        sealed_minutes=240,
        break_count=0,
        seal_qty_rank=1.0,
        minutes_to_close=120,
    )
    easiest = FillFeatures(seal_ratio=0.001, sealed_minutes=1, break_count=5, minutes_to_close=5)
    hardest_value = estimate_fill_probability(hardest)
    easiest_value = estimate_fill_probability(easiest)
    assert 0 < hardest_value < 0.1
    assert 0.5 < easiest_value <= 0.9


# --------------------------------------------------------------- 稳定抽样


def test_bernoulli_uniform_is_reproducible_per_snapshot() -> None:
    """同一订单 + 同一快照 → 同一骰子（重启/重放不翻案）；换快照或换单就变。"""
    first = bernoulli_uniform("42", NOW)
    assert first == bernoulli_uniform("42", NOW)
    assert 0.0 <= first < 1.0
    later = [bernoulli_uniform("42", NOW.replace(minute=m)) for m in range(5)]
    assert len(set(later)) > 1
    assert bernoulli_uniform("43", NOW) != first


# --------------------------------------------------------------- 撮合语义


def test_plan_seal_queue_respects_zero_probability() -> None:
    """概率 0 → 队首可成交也不放行；队列位置保持 0，本轮成交量作废。"""
    outcome = plan_seal_queue(
        side=Side.BUY,
        limit_price=LIMIT_UP,
        remaining_qty=1000,
        book=_sealed_book(),
        limit_up=LIMIT_UP,
        limit_down=Decimal("9.00"),
        state=_queued(),
        volume_now=1_001_000,
        fill_probability=0.0,
        order_key="42",
        now=NOW,
    )
    assert outcome.plan.fills == ()
    assert outcome.fill_gated is True
    assert outcome.state.queue_ahead == 0
    assert outcome.state.ref_volume == 1_001_000
    assert outcome.progressed == 0
    assert "book.limit_up_queued" in outcome.plan.gaps


def test_plan_seal_queue_probability_one_is_deterministic() -> None:
    """概率 1 → 不抽样，直接按确定性队列成交。"""
    outcome = plan_seal_queue(
        side=Side.BUY,
        limit_price=LIMIT_UP,
        remaining_qty=1000,
        book=_sealed_book(),
        limit_up=LIMIT_UP,
        limit_down=Decimal("9.00"),
        state=_queued(),
        volume_now=1_001_000,
        fill_probability=1.0,
        order_key="42",
        now=NOW,
    )
    assert outcome.fill_draw is None
    assert outcome.fill_gated is False
    assert [fill.qty for fill in outcome.plan.fills] == [1000]


def test_gated_round_keeps_front_position_for_next_round() -> None:
    """被挡下那轮不成交，下一轮（新快照）重新抽样，队列仍在队首。"""
    blocked = plan_seal_queue(
        side=Side.BUY,
        limit_price=LIMIT_UP,
        remaining_qty=1000,
        book=_sealed_book(),
        limit_up=LIMIT_UP,
        limit_down=Decimal("9.00"),
        state=_queued(),
        volume_now=1_001_000,
        fill_probability=0.0,
        order_key="42",
        now=NOW,
    )
    assert blocked.plan.fills == ()
    nxt = plan_seal_queue(
        side=Side.BUY,
        limit_price=LIMIT_UP,
        remaining_qty=1000,
        book=_sealed_book(ts=NOW.replace(second=30)),
        limit_up=LIMIT_UP,
        limit_down=Decimal("9.00"),
        state=blocked.state,
        volume_now=1_002_000,
        fill_probability=1.0,
        order_key="42",
        now=NOW.replace(second=30),
    )
    assert nxt.state.queue_ahead == 0
    assert [fill.qty for fill in nxt.plan.fills] == [1000]
