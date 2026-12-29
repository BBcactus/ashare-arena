"""M3 行情流纯函数信号单测（不连库）：阈值命中 / 缺失不伪造 / 陈旧 / 冷却。"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.marketdata.domain.quote_stream import (
    DepthLevel,
    QuoteStreamFrame,
    QuoteStreamRing,
    StreamBook,
    StreamTick,
)
from app.marketdata.domain.quote_stream_signals import (
    STREAM_SIGNAL_KINDS,
    STREAM_WATCH_METRICS,
    StreamSignalConfig,
    apply_signal_cooldown,
    cooldown_bucket,
    evaluate_stream_signals,
    required_signal_kinds,
)
from app.shared.kernel.time import CN_TZ

NOW = datetime(2026, 12, 24, 10, 30, 0, tzinfo=CN_TZ)
CODE = "600000"


def _tick(
    ts: datetime,
    price: float,
    *,
    volume: int = 100_000,
    change_pct: float = 0.0,
    code: str = CODE,
) -> StreamTick:
    px = Decimal(str(price))
    return StreamTick(
        code=code,
        price=px,
        change_pct=Decimal(str(change_pct)),
        volume=volume,
        amount=px * volume,
        open=px,
        high=px,
        low=px,
        prev_close=px,
        limit_up=px * Decimal("1.1"),
        limit_down=px * Decimal("0.9"),
        as_of=ts,
        source="tencent",
    )


def _book(
    ts: datetime,
    *,
    bid_qty: int = 1000,
    ask_qty: int = 1000,
    bid_price: float = 10.00,
    ask_price: float = 10.01,
    code: str = CODE,
) -> StreamBook:
    return StreamBook(
        code=code,
        bids=(DepthLevel(price=Decimal(str(bid_price)), qty=bid_qty),),
        asks=(DepthLevel(price=Decimal(str(ask_price)), qty=ask_qty),),
        as_of=ts,
        source="tencent",
    )


def _entry(
    ring: QuoteStreamRing,
    seq: int,
    ts: datetime,
    tick: StreamTick | None = None,
    book: StreamBook | None = None,
) -> None:
    ring.append_frame(
        QuoteStreamFrame(
            seq=seq,
            trade_date=ts.date(),
            ts=ts,
            as_of=ts,
            source="tencent",
            ticks=(tick,) if tick is not None else (),
            books=(book,) if book is not None else (),
            gaps=(),
        )
    )


def _flat_series(*, price_end: float = 10.30, volume_surge: bool = False) -> QuoteStreamRing:
    """NOW 前 200 秒、每 3 秒一拍的序列（覆盖 60s 基线与前 60s 对照窗）。"""
    ring = QuoteStreamRing(capacity=200, max_symbols=10)
    total = 67  # 200s / 3s
    for index in range(total):
        ts = NOW - timedelta(seconds=3 * (total - 1 - index))
        if index < total - 10:  # 最后 30 秒才跳涨（30s 前基准仍是 10.00）
            price = 10.00
        else:
            price = price_end
        # 前 60s 静态量，最近 60s 量放大（若 volume_surge）
        if volume_surge and ts > NOW - timedelta(seconds=60):
            volume = 100_000 + index * 2_000
        else:
            volume = 100_000 + index * 100
        _entry(ring, index + 1, ts, _tick(ts, price, volume=volume))
    return ring


def test_ret_30s_and_60s_up_signals_fire_with_full_explanation() -> None:
    ring = _flat_series(price_end=10.30)
    evaluation = evaluate_stream_signals(ring.series(CODE), code=CODE, now=NOW)
    assert evaluation.status == "ok"
    assert evaluation.fresh
    kinds = {signal.kind for signal in evaluation.signals}
    assert {"ret_30s_up", "ret_60s_up", "window_return_up"} <= kinds
    signal = next(s for s in evaluation.signals if s.kind == "ret_30s_up")
    payload = signal.to_payload()
    for key in (
        "code",
        "kind",
        "metric",
        "value",
        "op",
        "threshold",
        "reason",
        "as_of",
        "source",
        "window_seconds",
        "freshness",
    ):
        assert key in payload
    assert payload["code"] == CODE
    assert payload["metric"] == "ret_30s"
    assert payload["freshness"]["status"] == "fresh"
    assert payload["threshold"] == "0.01"


def test_thresholds_are_configurable_not_hardcoded() -> None:
    ring = _flat_series(price_end=10.30)
    strict = StreamSignalConfig(ret_30s_threshold=100.0, ret_60s_threshold=100.0, window_return_threshold=100.0, volume_surge_min_ratio=100.0, book_imbalance_threshold=1.0, spread_bps_threshold=100000.0)
    evaluation = evaluate_stream_signals(ring.series(CODE), code=CODE, now=NOW, config=strict)
    kinds = {signal.kind for signal in evaluation.signals}
    assert "ret_30s_up" not in kinds
    reasons = {skip.kind: skip.reason for skip in evaluation.skipped}
    assert reasons["ret_30s_up"] == "below_threshold"


def test_down_signals_fire_on_drop() -> None:
    ring = QuoteStreamRing(capacity=200, max_symbols=10)
    total = 30
    for index in range(total):
        ts = NOW - timedelta(seconds=3 * (total - 1 - index))
        price = 10.00 if index < 20 else 9.80
        _entry(ring, index + 1, ts, _tick(ts, price))
    evaluation = evaluate_stream_signals(ring.series(CODE), code=CODE, now=NOW)
    kinds = {signal.kind for signal in evaluation.signals}
    assert "ret_30s_down" in kinds
    signal = next(s for s in evaluation.signals if s.kind == "ret_30s_down")
    assert signal.threshold < 0
    assert signal.op == "<="


def test_volume_surge_uses_previous_window_baseline() -> None:
    ring = _flat_series(price_end=10.00, volume_surge=True)
    evaluation = evaluate_stream_signals(ring.series(CODE), code=CODE, now=NOW)
    assert evaluation.metrics["volume_surge_ratio"] is not None
    assert "volume_surge" in {signal.kind for signal in evaluation.signals}


def test_volume_surge_without_baseline_is_gap_not_fabricated() -> None:
    ring = QuoteStreamRing(capacity=100, max_symbols=10)
    for index in range(10):  # 只 30 秒，没有「前 60s」基线
        ts = NOW - timedelta(seconds=3 * (9 - index))
        _entry(ring, index + 1, ts, _tick(ts, 10.00, volume=100_000 + index * 100))
    evaluation = evaluate_stream_signals(ring.series(CODE), code=CODE, now=NOW)
    assert evaluation.metrics["volume_surge_ratio"] is None
    assert any(gap.startswith("signals.volume_surge:") for gap in evaluation.gaps)
    assert "volume_surge" not in {signal.kind for signal in evaluation.signals}
    skip = next(s for s in evaluation.skipped if s.kind == "volume_surge")
    assert skip.reason == "metric_missing"


def test_book_imbalance_and_spread_use_latest_book() -> None:
    ring = QuoteStreamRing(capacity=100, max_symbols=10)
    for index in range(20):
        ts = NOW - timedelta(seconds=3 * (19 - index))
        _entry(
            ring,
            index + 1,
            ts,
            _tick(ts, 10.00),
            _book(ts, bid_qty=3000, ask_qty=500, bid_price=10.00, ask_price=10.10),
        )
    evaluation = evaluate_stream_signals(ring.series(CODE), code=CODE, now=NOW)
    kinds = {signal.kind for signal in evaluation.signals}
    assert "book_imbalance_bid" in kinds
    assert "spread_wide" in kinds
    assert evaluation.metrics["book_imbalance"] is not None
    assert evaluation.metrics["spread_bps"] is not None


def test_no_book_records_gap_and_no_book_signals() -> None:
    ring = _flat_series(price_end=10.00)
    evaluation = evaluate_stream_signals(ring.series(CODE), code=CODE, now=NOW)
    assert evaluation.metrics["book_imbalance"] is None
    assert any(gap.startswith("features.book_imbalance") for gap in evaluation.gaps)
    assert not {"book_imbalance_bid", "book_imbalance_ask", "spread_wide"} & {
        signal.kind for signal in evaluation.signals
    }


def test_stale_data_returns_no_signals_and_none_metrics() -> None:
    ring = _flat_series(price_end=10.30)
    late = NOW + timedelta(seconds=60)
    evaluation = evaluate_stream_signals(ring.series(CODE), code=CODE, now=late)
    assert evaluation.status == "stale"
    assert evaluation.signals == ()
    assert all(value is None for value in evaluation.metrics.values())
    assert any(gap.startswith("signals.stale:") for gap in evaluation.gaps)
    assert all(skip.reason == "stale" for skip in evaluation.skipped)


def test_no_data_and_disabled_are_explicit() -> None:
    empty = evaluate_stream_signals([], code=CODE, now=NOW)
    assert empty.status == "no_data"
    assert empty.gaps == (f"signals.no_data:{CODE}",)
    assert empty.signals == ()

    disabled = evaluate_stream_signals([], code=CODE, now=NOW, config=StreamSignalConfig(enabled=False))
    assert disabled.status == "disabled"
    assert disabled.gaps == ("signals.disabled",)


def test_future_ticks_are_ignored() -> None:
    ring = _flat_series(price_end=10.30)
    earlier = NOW - timedelta(seconds=30)
    evaluation = evaluate_stream_signals(ring.series(CODE), code=CODE, now=earlier)
    assert evaluation.as_of is not None
    assert evaluation.as_of <= earlier
    assert "ret_30s_up" not in {signal.kind for signal in evaluation.signals}


def test_cooldown_suppresses_same_code_kind_within_window() -> None:
    ring = _flat_series(price_end=10.30)
    evaluation = evaluate_stream_signals(ring.series(CODE), code=CODE, now=NOW)
    first = [s for s in evaluation.signals if s.kind == "ret_30s_up"]
    assert first
    emitted, skipped = apply_signal_cooldown(
        first,
        now=NOW,
        last_fired={(CODE, "ret_30s_up"): NOW - timedelta(seconds=30)},
        cooldown_seconds=60,
    )
    assert emitted == []
    assert skipped[0].reason == "cooldown"
    assert skipped[0].retry_at == NOW + timedelta(seconds=30)

    emitted2, skipped2 = apply_signal_cooldown(
        first,
        now=NOW,
        last_fired={(CODE, "ret_30s_up"): NOW - timedelta(seconds=61)},
        cooldown_seconds=60,
    )
    assert len(emitted2) == 1
    assert skipped2 == []


def test_cooldown_bucket_changes_after_window() -> None:
    assert cooldown_bucket(NOW, 60) == cooldown_bucket(NOW + timedelta(seconds=59), 60)
    assert cooldown_bucket(NOW, 60) != cooldown_bucket(NOW + timedelta(seconds=60), 60)
    assert cooldown_bucket(NOW, 0) == int(NOW.timestamp())


def test_required_signal_kinds_maps_watch_metrics() -> None:
    assert required_signal_kinds(["ret_30s", "book_imbalance"]) == {
        "ret_30s_up",
        "ret_30s_down",
        "book_imbalance_bid",
        "book_imbalance_ask",
    }
    assert required_signal_kinds(["price"]) == frozenset()
    assert set(STREAM_WATCH_METRICS) <= {
        "ret_30s",
        "ret_60s",
        "window_return",
        "volume_delta",
        "volume_surge_ratio",
        "book_imbalance",
        "spread_bps",
    }


@pytest.mark.parametrize("kind", STREAM_SIGNAL_KINDS)
def test_signal_kinds_have_rules(kind: str) -> None:
    assert isinstance(kind, str) and kind
