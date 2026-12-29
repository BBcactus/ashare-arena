"""M3 行情流信号接入 watch 的单测（不连库）：评估器 + 适配器。

覆盖：命中走既有 `market.watch_hit` / 冷却桶去重 / 无订阅与陈旧不误触发 /
非流条件 dedupe 键不变 / 无订阅或流关闭显式 gap / 适配器状态机与租约隔离。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from app.agent.application.watch_evaluator import WATCH_HIT_EVENT, EvaluateWatches
from app.agent.domain.watch import WatchStreamSnapshot
from app.agent.infrastructure.watch_stream import MarketWatchStreamAdapter
from app.marketdata.application.stream_subscriptions import SubscribeQuoteStream
from app.marketdata.domain.quote_stream import QuoteStreamRing
from app.marketdata.domain.quote_stream_signals import StreamSignalConfig
from app.marketdata.domain.quote_stream_subscription import (
    StreamSubscriptionLimits,
)
from app.marketdata.infrastructure.stream_subscriptions import (
    InMemoryStreamSubscriptionRegistry,
)
from app.shared.kernel.time import CN_TZ
from tests.identity_fixtures import agent_uuid
from tests.test_quote_stream_signals import NOW as RING_NOW
from tests.test_quote_stream_signals import _entry, _flat_series, _tick
from tests.test_watch_evaluator import (
    NOW,
    FakeEventStore,
    FakeQuotes,
    FakeWatchRepo,
    _item,
    _quote,
)

AGENT = agent_uuid(1)
OTHER = agent_uuid(2)
CODE = "600000"


class FakeStreams:
    """按 watch_item_id 返回预置快照，并记录每次调用。"""

    def __init__(self, snapshots: dict[int, WatchStreamSnapshot] | None = None) -> None:
        self.snapshots = dict(snapshots or {})
        self.calls: list[dict] = []

    def snapshot(
        self,
        code: str,
        *,
        at: datetime,
        agent_id: UUID,
        watch_item_id: int | None,
        metrics,
    ) -> WatchStreamSnapshot:
        self.calls.append(
            {
                "code": code,
                "at": at,
                "agent_id": agent_id,
                "watch_item_id": watch_item_id,
                "metrics": tuple(metrics),
            }
        )
        snapshot = self.snapshots.get(watch_item_id or 0)
        if snapshot is not None:
            return snapshot
        return WatchStreamSnapshot(
            code=code,
            subscribed=True,
            status="ok",
            source="tencent",
            as_of=at,
            age_seconds=3.0,
            price=Decimal("10.30"),
            change_pct=Decimal("0.03"),
            metrics={
                "price": Decimal("10.30"),
                "change_pct": Decimal("0.03"),
                "ret_30s": Decimal("0.03"),
            },
        )


def _event_store(agent_id: UUID = AGENT) -> FakeEventStore:
    store = FakeEventStore()
    store.subscribe(agent_id)
    return store


async def _run(repo, quotes, store, streams, *, now=NOW):
    evaluator = EvaluateWatches(
        repo,
        quotes,
        store,
        streams=streams,
        stream_cooldown_seconds=60,
    )
    return await evaluator.execute(now=now)


async def test_stream_condition_hit_publishes_existing_watch_hit_event() -> None:
    item = _item(
        item_id=5,
        conditions=[{"metric": "ret_30s", "op": ">=", "value": "0.02"}],
    )
    repo = FakeWatchRepo([item])
    quotes = FakeQuotes({CODE: _quote(price="10.30", limit_up="11.50", change_pct="0.03")})
    store = _event_store()
    streams = FakeStreams()
    result = await _run(repo, quotes, store, streams)

    assert result.hits == 1 and result.published == 1
    assert result.gaps == []
    assert streams.calls[0]["watch_item_id"] == 5
    assert streams.calls[0]["agent_id"] == AGENT
    assert streams.calls[0]["metrics"] == ("ret_30s",)
    assert len(store.events) == 1
    event = store.events[0]
    assert event.type == WATCH_HIT_EVENT
    assert event.subject_type == "watch_item"
    payload = event.payload
    assert payload["watch_item_id"] == 5
    assert payload["trigger"] == "custom"
    assert payload["source"] == "tencent"
    assert payload["conditions"] == [{"metric": "ret_30s", "op": ">=", "value": "0.02"}]
    assert payload["metrics"]["ret_30s"] == "0.03"
    stream = payload["stream"]
    assert stream["status"] == "ok" and stream["subscribed"] is True
    assert stream["source"] == "tencent"
    assert stream["metrics"]["ret_30s"] == "0.03"
    assert stream["gaps"] == []
    assert payload["gaps"] == []
    assert event.dedupe_key.endswith(":custom:stream:ret_30s_down,ret_30s_up:" + event.dedupe_key.rsplit(":", 1)[-1])
    assert [wake[1] for wake in store.wakes] == [AGENT]


async def test_stream_condition_respects_cooldown_bucket() -> None:
    item = _item(
        item_id=6,
        conditions=[{"metric": "ret_30s", "op": ">=", "value": "0.02"}],
    )
    repo = FakeWatchRepo([item])
    store = _event_store()
    streams = FakeStreams()

    def quotes_at(moment: datetime) -> FakeQuotes:
        return FakeQuotes(
            {CODE: _quote(price="10.30", limit_up="11.50", change_pct="0.03", as_of=moment)}
        )

    first = await _run(repo, quotes_at(NOW), store, streams, now=NOW)
    assert first.published == 1
    # 同一 60s 桶内再命中：不重复发布事件，显式记 cooldown gap
    same_bucket = NOW + timedelta(seconds=10)
    second = await _run(repo, quotes_at(same_bucket), store, streams, now=same_bucket)
    assert second.hits == 1 and second.published == 0
    assert f"watch.stream:{CODE}:cooldown" in second.gaps
    assert len(store.events) == 1
    # 下一个冷却桶：可再次命中（新 dedupe_key），不重复唤醒同 key
    next_bucket = NOW + timedelta(seconds=60)
    third = await _run(repo, quotes_at(next_bucket), store, streams, now=next_bucket)
    assert third.published == 1
    assert len(store.events) == 2
    assert store.events[0].dedupe_key != store.events[1].dedupe_key


async def test_stream_item_no_subscription_does_not_fire_and_records_gap() -> None:
    item = _item(
        item_id=7,
        conditions=[{"metric": "book_imbalance", "op": ">=", "value": "0.5"}],
    )
    repo = FakeWatchRepo([item])
    quotes = FakeQuotes({CODE: _quote(price="10.30", limit_up="11.50")})
    store = _event_store()
    streams = FakeStreams(
        {
            7: WatchStreamSnapshot(
                code=CODE,
                subscribed=False,
                status="no_subscription",
                gaps=(f"watch.stream:{CODE}:no_subscription",),
            )
        }
    )
    result = await _run(repo, quotes, store, streams)
    assert result.hits == 0 and result.published == 0
    assert f"watch.stream:{CODE}:no_subscription" in result.gaps
    assert store.events == []
    assert streams.calls[0]["metrics"] == ("book_imbalance",)


async def test_stream_item_stale_snapshot_is_not_usable() -> None:
    item = _item(
        item_id=8,
        conditions=[{"metric": "ret_30s", "op": ">=", "value": "0.01"}],
    )
    repo = FakeWatchRepo([item])
    quotes = FakeQuotes({CODE: _quote(price="10.30", limit_up="11.50")})
    store = _event_store()
    streams = FakeStreams(
        {
            8: WatchStreamSnapshot(
                code=CODE,
                subscribed=True,
                status="stale",
                gaps=("signals.stale:age=40.0s",),
            )
        }
    )
    result = await _run(repo, quotes, store, streams)
    assert result.hits == 0
    assert "signals.stale:age=40.0s" in result.gaps
    assert store.events == []


async def test_stream_condition_below_threshold_no_hit() -> None:
    item = _item(
        item_id=9,
        conditions=[{"metric": "ret_30s", "op": ">=", "value": "0.05"}],
    )
    repo = FakeWatchRepo([item])
    quotes = FakeQuotes({CODE: _quote(price="10.30", limit_up="11.50")})
    store = _event_store()
    result = await _run(repo, quotes, store, FakeStreams())
    assert result.hits == 0
    assert store.events == []


async def test_plain_watch_dedupe_and_flow_unchanged() -> None:
    item = _item(
        item_id=10,
        conditions=[{"metric": "change_pct", "op": ">=", "value": "0.02"}],
    )
    repo = FakeWatchRepo([item])
    quotes = FakeQuotes({CODE: _quote(price="10.30", limit_up="11.50", change_pct="0.03")})
    store = _event_store()
    streams = FakeStreams()
    result = await _run(repo, quotes, store, streams)
    assert result.published == 1
    assert streams.calls == []
    event = store.events[0]
    assert event.dedupe_key == f"watch_hit:{AGENT}:10:{CODE}:2026-11-20:custom"
    assert "stream" not in event.payload


async def test_missing_stream_port_records_gap_not_hit() -> None:
    item = _item(
        item_id=11,
        conditions=[{"metric": "ret_30s", "op": ">=", "value": "0.01"}],
    )
    repo = FakeWatchRepo([item])
    quotes = FakeQuotes({CODE: _quote(price="10.30", limit_up="11.50")})
    store = _event_store()
    result = await _run(repo, quotes, store, None)
    assert result.hits == 0
    assert "watch.stream:unavailable" in result.gaps


async def test_stream_item_can_be_built_from_stream_snapshot_without_quote() -> None:
    item = _item(
        item_id=12,
        conditions=[{"metric": "ret_30s", "op": ">=", "value": "0.02"}],
    )
    repo = FakeWatchRepo([item])
    # 没有 quote 报价，但流快照可用（ring 本身是行情来源）
    quotes = FakeQuotes({})
    store = _event_store()
    result = await _run(repo, quotes, store, FakeStreams())
    assert result.published == 1
    payload = store.events[0].payload
    assert payload["price"] == "10.30"
    assert f"watch.quote:{CODE}:missing" in result.gaps


# ------------------------------------------------------------ 适配器 ---------


def _adapter(
    ring: QuoteStreamRing | None,
    registry: InMemoryStreamSubscriptionRegistry | None,
    *,
    enabled: bool = True,
    config: StreamSignalConfig | None = None,
) -> MarketWatchStreamAdapter:
    return MarketWatchStreamAdapter(
        ring,
        registry,
        config or StreamSignalConfig(),
        enabled=enabled,
    )


async def _subscribe(
    registry, *, agent_id=AGENT, codes=CODE, watch_item_id=None, signal_kinds=None, now=RING_NOW
):
    await SubscribeQuoteStream(
        registry,
        limits=StreamSubscriptionLimits(),
        clock=lambda: now,
        session_check=lambda _m: True,
    ).execute(
        agent_id=agent_id,
        codes=codes,
        watch_item_id=watch_item_id,
        signal_kinds=signal_kinds,
        now=now,
    )


async def test_adapter_status_machine_gaps() -> None:
    ring = _flat_series(price_end=10.30)
    registry = InMemoryStreamSubscriptionRegistry()

    disabled = _adapter(ring, registry, enabled=False).snapshot(
        CODE, at=RING_NOW, agent_id=AGENT, watch_item_id=None, metrics=["ret_30s"]
    )
    assert disabled.status == "disabled"
    assert disabled.gaps == (f"watch.stream:{CODE}:disabled",)

    no_ring = _adapter(None, registry).snapshot(
        CODE, at=RING_NOW, agent_id=AGENT, watch_item_id=None, metrics=["ret_30s"]
    )
    assert no_ring.status == "unavailable"

    no_registry = _adapter(ring, None).snapshot(
        CODE, at=RING_NOW, agent_id=AGENT, watch_item_id=None, metrics=["ret_30s"]
    )
    assert no_registry.status == "unavailable"
    assert no_registry.gaps == (f"watch.stream:{CODE}:subscriptions_unavailable",)

    # 未订阅
    unsub = _adapter(ring, registry).snapshot(
        CODE, at=RING_NOW, agent_id=AGENT, watch_item_id=None, metrics=["ret_30s"]
    )
    assert unsub.status == "no_subscription"
    assert unsub.subscribed is False
    assert unsub.metrics == {}


async def test_adapter_ok_metrics_signals_and_lease_scope() -> None:
    ring = _flat_series(price_end=10.30)
    registry = InMemoryStreamSubscriptionRegistry()
    await _subscribe(registry, watch_item_id=21, signal_kinds="ret_30s_up,ret_30s_down")

    snap = _adapter(ring, registry).snapshot(
        CODE, at=RING_NOW, agent_id=AGENT, watch_item_id=21, metrics=["ret_30s"]
    )
    assert snap.status == "ok" and snap.subscribed
    assert snap.source == "tencent"
    assert snap.metrics["ret_30s"] == Decimal("0.0300")
    assert snap.price == Decimal("10.30")
    assert any(s["kind"] == "ret_30s_up" for s in snap.signals)
    payload = snap.payload()
    assert payload["status"] == "ok"
    assert payload["metrics"]["ret_30s"] == "0.030000"

    # 租约绑定了 watch_item_id=21：其它条目 / 其它 agent / 其它代码不命中
    wrong_item = _adapter(ring, registry).snapshot(
        CODE, at=RING_NOW, agent_id=AGENT, watch_item_id=22, metrics=["ret_30s"]
    )
    assert wrong_item.status == "no_subscription"
    other_agent = _adapter(ring, registry).snapshot(
        CODE, at=RING_NOW, agent_id=OTHER, watch_item_id=21, metrics=["ret_30s"]
    )
    assert other_agent.status == "no_subscription"
    # 未要求的信号种类不覆盖
    other_kind = _adapter(ring, registry).snapshot(
        CODE, at=RING_NOW, agent_id=AGENT, watch_item_id=21, metrics=["volume_surge_ratio"]
    )
    assert other_kind.status == "no_subscription"


async def test_adapter_outside_trading_and_stale() -> None:
    ring = _flat_series(price_end=10.30)
    registry = InMemoryStreamSubscriptionRegistry()
    await _subscribe(registry)

    night = datetime(2026, 12, 24, 20, 0, 0, tzinfo=CN_TZ)
    outside = _adapter(ring, registry).snapshot(
        CODE, at=night, agent_id=AGENT, watch_item_id=None, metrics=["ret_30s"]
    )
    assert outside.status == "outside_trading"
    assert outside.gaps == (f"watch.stream:{CODE}:outside_trading",)

    # 交易时段内但 ring 最新拍已超过陈旧阈值
    late = RING_NOW + timedelta(seconds=60)
    stale = _adapter(ring, registry).snapshot(
        CODE, at=late, agent_id=AGENT, watch_item_id=None, metrics=["ret_30s"]
    )
    assert stale.status == "stale"
    assert stale.signals == ()
    assert all(value is None for value in stale.metrics.values())

    # ring 无该票
    empty_ring = QuoteStreamRing(capacity=10, max_symbols=5)
    no_data = _adapter(empty_ring, registry).snapshot(
        CODE, at=RING_NOW, agent_id=AGENT, watch_item_id=None, metrics=["ret_30s"]
    )
    assert no_data.status == "no_data"


async def test_adapter_uses_ring_book_for_book_metric() -> None:
    ring = QuoteStreamRing(capacity=100, max_symbols=5)
    for index in range(20):
        ts = RING_NOW - timedelta(seconds=3 * (19 - index))
        _entry(
            ring,
            index + 1,
            ts,
            _tick(ts, 10.00),
        )
    # 再补一帧带五档（同一 ring 序列）
    ts = RING_NOW + timedelta(seconds=3)
    from app.marketdata.domain.quote_stream import QuoteStreamFrame
    from tests.test_quote_stream_signals import _book

    ring.append_frame(
        QuoteStreamFrame(
            seq=21,
            trade_date=ts.date(),
            ts=ts,
            as_of=ts,
            source="tencent",
            ticks=(_tick(ts, 10.00),),
            books=(_book(ts, bid_qty=3000, ask_qty=500),),
            gaps=(),
        )
    )
    registry = InMemoryStreamSubscriptionRegistry()
    await _subscribe(registry)
    at = ts + timedelta(seconds=1)
    snap = _adapter(ring, registry).snapshot(
        CODE, at=at, agent_id=AGENT, watch_item_id=None, metrics=["book_imbalance"]
    )
    assert snap.status == "ok"
    assert round(float(snap.metrics["book_imbalance"]), 4) == 0.7143
