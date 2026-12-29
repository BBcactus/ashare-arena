"""watch 的行情流信号适配器（M3，`WatchStreamPort` 实现）。

- 只读进程内 `QuoteStreamRing` + 订阅租约表，调 marketdata 纯函数
  `evaluate_stream_signals`（不另算一套特征）；
- 订阅缺失 / 非交易时段 / 流关闭 / 陈旧 / 无数据 → 显式 gap，`status != "ok"`，
  不补 0、不伪造信号；
- 纯同步只读，不写库、不发事件、不唤醒（命中仍由 `EvaluateWatches` 走既有
  `market.watch_hit` 事件路径）。
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from app.agent.domain.watch import WatchStreamSnapshot
from app.marketdata.application.stream_subscriptions import in_trading_session
from app.marketdata.domain.quote_stream import QuoteStreamRing
from app.marketdata.domain.quote_stream_signals import (
    StreamSignalConfig,
    evaluate_stream_signals,
    required_signal_kinds,
)
from app.marketdata.domain.quote_stream_subscription import (
    StreamSubscriptionRegistryPort,
)


class MarketWatchStreamAdapter:
    """`WatchStreamPort` 的进程内实现（ring + 订阅租约表）。"""

    def __init__(
        self,
        ring: QuoteStreamRing | None,
        subscriptions: StreamSubscriptionRegistryPort | None,
        config: StreamSignalConfig | None = None,
        *,
        enabled: bool = False,
    ) -> None:
        self._ring = ring
        self._subscriptions = subscriptions
        self._config = config or StreamSignalConfig()
        self._enabled = enabled

    def snapshot(
        self,
        code: str,
        *,
        at: datetime,
        agent_id: UUID,
        watch_item_id: int | None,
        metrics: Sequence[str],
    ) -> WatchStreamSnapshot:
        if not self._enabled or not self._config.enabled:
            return WatchStreamSnapshot(
                code=code,
                subscribed=False,
                status="disabled",
                gaps=(f"watch.stream:{code}:disabled",),
            )
        if self._ring is None:
            return WatchStreamSnapshot(
                code=code,
                subscribed=False,
                status="unavailable",
                gaps=(f"watch.stream:{code}:unavailable",),
            )
        if self._subscriptions is None:
            return WatchStreamSnapshot(
                code=code,
                subscribed=False,
                status="unavailable",
                gaps=(f"watch.stream:{code}:subscriptions_unavailable",),
            )
        if not in_trading_session(at):
            return WatchStreamSnapshot(
                code=code,
                subscribed=False,
                status="outside_trading",
                gaps=(f"watch.stream:{code}:outside_trading",),
            )
        leases = self._subscriptions.active_leases(agent_id, now=at)
        required = required_signal_kinds(metrics)
        lease = next(
            (
                item
                for item in leases
                if item.covers(
                    at=at,
                    code=code,
                    watch_item_id=watch_item_id,
                    required_kinds=required,
                )
            ),
            None,
        )
        if lease is None:
            return WatchStreamSnapshot(
                code=code,
                subscribed=False,
                status="no_subscription",
                gaps=(f"watch.stream:{code}:no_subscription",),
            )
        entries = self._ring.series(code)
        evaluation = evaluate_stream_signals(
            entries, code=code, now=at, config=self._config
        )
        return WatchStreamSnapshot(
            code=code,
            subscribed=True,
            status=evaluation.status,
            source=evaluation.source,
            as_of=evaluation.as_of,
            age_seconds=evaluation.age_seconds,
            price=evaluation.metrics.get("price"),
            change_pct=evaluation.metrics.get("change_pct"),
            metrics=dict(evaluation.metrics),
            gaps=evaluation.gaps,
            signals=tuple(signal.to_payload() for signal in evaluation.signals),
        )


__all__ = ["MarketWatchStreamAdapter"]
