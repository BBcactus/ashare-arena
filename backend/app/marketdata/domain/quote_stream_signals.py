"""行情流特征/信号（M3）：纯领域，零框架依赖。

设计稿：`docs/design/agent-realtime-market-stream-research.md` §4.8 / §6.2。

- 只读 `RingEntry`（3s ring 的 tick+五档），复用 M2 的 `_compute_features`
  （窗口收益 / ret_30s / ret_60s / 五档失衡 / 价差），在此之上补 60s 量能基线比
  `volume_surge_ratio`；
- 缺数据 / 新鲜度超时 / 非法值 → 对应指标为 `None` + 显式 gap，**不补 0、不伪造信号**；
- 阈值/窗口/冷却/陈旧秒全部来自 `StreamSignalConfig`（Settings 装配），不硬编码唯一阈值；
- 同一 `(code, signal_kind)` 的冷却去重由 `apply_signal_cooldown` 提供；watch 事件路径
  用等价的「条目 + 代码 + 冷却桶」dedupe（见 `agent/application/watch_evaluator.py`）。
"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from app.marketdata.domain.quote_stream import RingEntry, StreamBook, StreamTick
from app.marketdata.domain.quote_stream_view import (
    STREAM_FEATURE_VERSION,
    _age_seconds,
    _compute_features,
    _to_cn_aware,
)

#: 信号评估形状版本（响应/事件里显式带出，改字段时递增）。
STREAM_SIGNAL_VERSION = "stream_signals.v1"

#: 信号种类（订阅 `signal_kinds` 与冷却键的合法值）。
STREAM_SIGNAL_KINDS: tuple[str, ...] = (
    "ret_30s_up",
    "ret_30s_down",
    "ret_60s_up",
    "ret_60s_down",
    "window_return_up",
    "window_return_down",
    "volume_surge",
    "book_imbalance_bid",
    "book_imbalance_ask",
    "spread_wide",
)

#: 可由 3s ring 计算的流指标（watch 条件 DSL 可用的扩展 metric）。
STREAM_WATCH_METRICS: tuple[str, ...] = (
    "ret_30s",
    "ret_60s",
    "window_return",
    "volume_delta",
    "volume_surge_ratio",
    "book_imbalance",
    "spread_bps",
)

#: watch 指标 → 需要订阅覆盖的信号种类（用于租约匹配；None = 指标本身不依赖特定信号）。
METRIC_SIGNAL_KINDS: dict[str, frozenset[str]] = {
    "ret_30s": frozenset({"ret_30s_up", "ret_30s_down"}),
    "ret_60s": frozenset({"ret_60s_up", "ret_60s_down"}),
    "window_return": frozenset({"window_return_up", "window_return_down"}),
    "volume_delta": frozenset({"volume_surge"}),
    "volume_surge_ratio": frozenset({"volume_surge"}),
    "book_imbalance": frozenset({"book_imbalance_bid", "book_imbalance_ask"}),
    "spread_bps": frozenset({"spread_wide"}),
}

# -- 默认阈值（Settings 可覆盖；默认值取 M3 设计稿 §4.8，保留正常有意义的信号） ----
STREAM_SIGNAL_RET_30S_THRESHOLD = Decimal("0.01")
STREAM_SIGNAL_RET_60S_THRESHOLD = Decimal("0.015")
STREAM_SIGNAL_WINDOW_RETURN_THRESHOLD = Decimal("0.02")
STREAM_SIGNAL_VOLUME_SURGE_RATIO = Decimal("2.5")
STREAM_SIGNAL_BOOK_IMBALANCE_THRESHOLD = Decimal("0.5")
STREAM_SIGNAL_SPREAD_BPS_THRESHOLD = Decimal(30)
STREAM_SIGNAL_VOLUME_WINDOW_SECONDS = 60
STREAM_SIGNAL_WINDOW_SECONDS = 180
STREAM_SIGNAL_COOLDOWN_SECONDS = 60
STREAM_SIGNAL_STALE_SECONDS = 15.0
STREAM_SIGNAL_MAX_AGE_SECONDS = 60


@dataclass(frozen=True, slots=True)
class StreamSignalConfig:
    """信号阈值/窗口/冷却（全部可配）。"""

    enabled: bool = True
    ret_30s_threshold: Decimal = STREAM_SIGNAL_RET_30S_THRESHOLD
    ret_60s_threshold: Decimal = STREAM_SIGNAL_RET_60S_THRESHOLD
    window_return_threshold: Decimal = STREAM_SIGNAL_WINDOW_RETURN_THRESHOLD
    volume_surge_min_ratio: Decimal = STREAM_SIGNAL_VOLUME_SURGE_RATIO
    book_imbalance_threshold: Decimal = STREAM_SIGNAL_BOOK_IMBALANCE_THRESHOLD
    spread_bps_threshold: Decimal = STREAM_SIGNAL_SPREAD_BPS_THRESHOLD
    volume_window_seconds: int = STREAM_SIGNAL_VOLUME_WINDOW_SECONDS
    window_seconds: int = STREAM_SIGNAL_WINDOW_SECONDS
    cooldown_seconds: int = STREAM_SIGNAL_COOLDOWN_SECONDS
    stale_after_seconds: float = STREAM_SIGNAL_STALE_SECONDS
    #: ring 里最多回看的秒数（窗口 + 60s 基准 + 余量；超出不看）。
    max_lookback_seconds: int = STREAM_SIGNAL_MAX_AGE_SECONDS

    def threshold_for(self, kind: str) -> Decimal:
        return _threshold_for(kind, self)

    def window_for(self, kind: str) -> int:
        if kind in ("ret_30s_up", "ret_30s_down"):
            return 30
        if kind in ("ret_60s_up", "ret_60s_down"):
            return 60
        if kind == "volume_surge":
            return self.volume_window_seconds
        return self.window_seconds


def _threshold_for(kind: str, config: StreamSignalConfig) -> Decimal:
    if kind in ("ret_30s_up", "ret_30s_down"):
        return config.ret_30s_threshold
    if kind in ("ret_60s_up", "ret_60s_down"):
        return config.ret_60s_threshold
    if kind in ("window_return_up", "window_return_down"):
        return config.window_return_threshold
    if kind == "volume_surge":
        return config.volume_surge_min_ratio
    if kind in ("book_imbalance_bid", "book_imbalance_ask"):
        return config.book_imbalance_threshold
    return config.spread_bps_threshold


#: kind → (metric, 比较方向, 阈值符号)。`up` 比较 `>= +阈值`，`down` 比较 `<= -阈值`。
_SIGNAL_RULES: dict[str, tuple[str, str, int]] = {
    "ret_30s_up": ("ret_30s", ">=", 1),
    "ret_30s_down": ("ret_30s", "<=", -1),
    "ret_60s_up": ("ret_60s", ">=", 1),
    "ret_60s_down": ("ret_60s", "<=", -1),
    "window_return_up": ("window_return", ">=", 1),
    "window_return_down": ("window_return", "<=", -1),
    "volume_surge": ("volume_surge_ratio", ">=", 1),
    "book_imbalance_bid": ("book_imbalance", ">=", 1),
    "book_imbalance_ask": ("book_imbalance", "<=", -1),
    "spread_wide": ("spread_bps", ">=", 1),
}


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() else None


def _dec_str(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


@dataclass(frozen=True, slots=True)
class StreamSignal:
    """单条命中信号（自带解释：值、阈值、原因、来源、新鲜度）。"""

    code: str
    kind: str
    metric: str
    value: Decimal
    op: str
    threshold: Decimal
    reason: str
    as_of: datetime
    source: str | None
    window_seconds: int
    freshness: Mapping[str, Any]

    def to_payload(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "kind": self.kind,
            "metric": self.metric,
            "value": str(self.value),
            "op": self.op,
            "threshold": str(self.threshold),
            "reason": self.reason,
            "as_of": _to_cn_aware(self.as_of).isoformat(),
            "source": self.source,
            "window_seconds": self.window_seconds,
            "freshness": dict(self.freshness),
        }


@dataclass(frozen=True, slots=True)
class SignalSkip:
    """未触发原因（可观测：阈值未达 / 指标缺失 / 陈旧 / 无数据 / 关闭）。"""

    kind: str
    reason: str
    metric: str | None = None
    value: Decimal | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "reason": self.reason,
            "metric": self.metric,
            "value": _dec_str(self.value),
        }


@dataclass(frozen=True, slots=True)
class StreamSignalEvaluation:
    """一只标的的流特征 + 信号评估结果。"""

    code: str
    status: str  # ok | stale | no_data | disabled
    as_of: datetime | None
    source: str | None
    age_seconds: float | None
    stale_after_seconds: float
    metrics: Mapping[str, Decimal | None]
    signals: tuple[StreamSignal, ...]
    skipped: tuple[SignalSkip, ...]
    gaps: tuple[str, ...]
    version: str = STREAM_SIGNAL_VERSION
    feature_version: str = STREAM_FEATURE_VERSION

    @property
    def fresh(self) -> bool:
        return self.status == "ok"

    def freshness(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "age_seconds": (
                None if self.age_seconds is None else round(self.age_seconds, 3)
            ),
            "stale_after_seconds": self.stale_after_seconds,
            "as_of": None if self.as_of is None else _to_cn_aware(self.as_of).isoformat(),
        }

    def to_payload(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "status": self.status,
            "as_of": None if self.as_of is None else _to_cn_aware(self.as_of).isoformat(),
            "source": self.source,
            "freshness": self.freshness(),
            "metrics": {name: _dec_str(value) for name, value in self.metrics.items()},
            "signals": [signal.to_payload() for signal in self.signals],
            "skipped": [skip.to_payload() for skip in self.skipped],
            "gaps": list(self.gaps),
            "version": self.version,
            "feature_version": self.feature_version,
        }


def _empty_metrics() -> dict[str, Decimal | None]:
    return {
        "price": None,
        "change_pct": None,
        "ret_30s": None,
        "ret_60s": None,
        "window_return": None,
        "volume_delta": None,
        "volume_surge_ratio": None,
        "book_imbalance": None,
        "spread_bps": None,
    }


def _volume_between(
    ticks: Sequence[StreamTick], start: datetime, end: datetime
) -> tuple[int | None, str | None]:
    """累计成交量在 `(start, end]` 的增量；缺基准 / 归零时返回 `(None, 原因)`。"""
    start_cn = _to_cn_aware(start)
    end_cn = _to_cn_aware(end)
    baseline: StreamTick | None = None
    tail: StreamTick | None = None
    for tick in ticks:
        moment = _to_cn_aware(tick.as_of)
        if moment <= start_cn:
            baseline = tick
        if moment <= end_cn:
            tail = tick
        else:
            break
    if baseline is None or tail is None:
        return None, "no_baseline"
    if tail.volume < baseline.volume:
        return None, "volume_reset"
    return tail.volume - baseline.volume, None


def _volume_surge_ratio(
    ticks: Sequence[StreamTick], *, anchor: datetime, window_seconds: int
) -> tuple[Decimal | None, str | None]:
    """最近一个窗口的成交量 / 前一个窗口的成交量；基线缺失时不伪造。"""
    window = max(1, int(window_seconds))
    span = timedelta(seconds=window)
    recent, reason = _volume_between(ticks, anchor - span, anchor)
    if recent is None:
        return None, reason
    previous, prev_reason = _volume_between(ticks, anchor - span - span, anchor - span)
    if previous is None:
        return None, f"prev_{prev_reason}"
    if previous <= 0:
        return None, "no_baseline_volume"
    ratio = Decimal(recent) / Decimal(previous)
    return ratio.quantize(Decimal("0.0001")), None


def _fresh_tick(entries: Sequence[RingEntry], now: datetime) -> tuple[StreamTick | None, StreamBook | None]:
    now_cn = _to_cn_aware(now)
    tick: StreamTick | None = None
    book: StreamBook | None = None
    for entry in entries:
        if _to_cn_aware(entry.as_of) > now_cn:
            continue
        if entry.tick is not None:
            tick = entry.tick
        if entry.book is not None:
            book = entry.book
    return tick, book


def evaluate_stream_signals(
    entries: Sequence[RingEntry],
    *,
    code: str,
    now: datetime,
    config: StreamSignalConfig | None = None,
) -> StreamSignalEvaluation:
    """由 3s ring 的 tick+五档评估 M3 信号（纯函数）。

    - `as_of > now` 的拍不参与（防回放/未来函数）；
    - 最新拍年龄 > `stale_after_seconds` → `status="stale"`、全部指标 `None`、不发信号；
    - 无有效拍 → `status="no_data"`；
    - 关闭 → `status="disabled"`；
    - 其余指标缺失 → 指标 `None` + gap，并记 `skipped(reason="metric_missing")`。
    """
    cfg = config or StreamSignalConfig()
    now_cn = _to_cn_aware(now)
    if not cfg.enabled:
        return StreamSignalEvaluation(
            code=code,
            status="disabled",
            as_of=None,
            source=None,
            age_seconds=None,
            stale_after_seconds=cfg.stale_after_seconds,
            metrics=_empty_metrics(),
            signals=(),
            skipped=tuple(
                SignalSkip(kind=kind, reason="disabled", metric=_SIGNAL_RULES[kind][0])
                for kind in STREAM_SIGNAL_KINDS
            ),
            gaps=("signals.disabled",),
        )

    lookback = timedelta(
        seconds=max(cfg.window_seconds, cfg.volume_window_seconds * 2, 120) + 15
    )
    visible = [
        entry
        for entry in entries
        if now_cn - lookback <= _to_cn_aware(entry.as_of) <= now_cn
    ]
    latest_tick, latest_book = _fresh_tick(visible, now_cn)
    as_of = latest_tick.as_of if latest_tick is not None else (
        latest_book.as_of if latest_book is not None else None
    )
    source = latest_tick.source if latest_tick is not None else (
        latest_book.source if latest_book is not None else None
    )
    if as_of is None:
        return StreamSignalEvaluation(
            code=code,
            status="no_data",
            as_of=None,
            source=None,
            age_seconds=None,
            stale_after_seconds=cfg.stale_after_seconds,
            metrics=_empty_metrics(),
            signals=(),
            skipped=tuple(
                SignalSkip(kind=kind, reason="no_data", metric=_SIGNAL_RULES[kind][0])
                for kind in STREAM_SIGNAL_KINDS
            ),
            gaps=(f"signals.no_data:{code}",),
        )

    age = _age_seconds(now_cn, as_of)
    if age > cfg.stale_after_seconds:
        return StreamSignalEvaluation(
            code=code,
            status="stale",
            as_of=as_of,
            source=source,
            age_seconds=age,
            stale_after_seconds=cfg.stale_after_seconds,
            metrics=_empty_metrics(),
            signals=(),
            skipped=tuple(
                SignalSkip(kind=kind, reason="stale", metric=_SIGNAL_RULES[kind][0])
                for kind in STREAM_SIGNAL_KINDS
            ),
            gaps=(f"signals.stale:age={age:.1f}s",),
        )

    anchor = _to_cn_aware(as_of)
    window_entries = [
        entry
        for entry in visible
        if anchor - timedelta(seconds=cfg.window_seconds)
        <= _to_cn_aware(entry.as_of)
        <= anchor
    ]
    features, feature_gaps = _compute_features(
        window_entries, visible, code=code, now=now_cn
    )
    ticks = [entry.tick for entry in visible if entry.tick is not None]
    surge_ratio, surge_reason = _volume_surge_ratio(
        ticks, anchor=anchor, window_seconds=cfg.volume_window_seconds
    )
    gaps = list(feature_gaps)
    if surge_reason is not None:
        gaps.append(f"signals.volume_surge:{surge_reason}")

    metrics: dict[str, Decimal | None] = {
        "price": _decimal(features.get("price")),
        "change_pct": _decimal(features.get("change_pct")),
        "ret_30s": _decimal(features.get("ret_30s")),
        "ret_60s": _decimal(features.get("ret_60s")),
        "window_return": _decimal(features.get("window_return")),
        "volume_delta": _decimal(features.get("volume_delta")),
        "volume_surge_ratio": surge_ratio,
        "book_imbalance": _decimal(features.get("book_imbalance")),
        "spread_bps": _decimal(features.get("spread_bps")),
    }
    freshness = {
        "status": "fresh",
        "age_seconds": round(age, 3),
        "stale_after_seconds": cfg.stale_after_seconds,
        "as_of": anchor.isoformat(),
    }
    signals: list[StreamSignal] = []
    skipped: list[SignalSkip] = []
    for kind in STREAM_SIGNAL_KINDS:
        metric, op, direction = _SIGNAL_RULES[kind]
        value = metrics.get(metric)
        if value is None:
            skipped.append(SignalSkip(kind=kind, reason="metric_missing", metric=metric))
            continue
        threshold = cfg.threshold_for(kind) * direction
        met = value >= threshold if op == ">=" else value <= threshold
        if not met:
            skipped.append(
                SignalSkip(
                    kind=kind, reason="below_threshold", metric=metric, value=value
                )
            )
            continue
        reason = f"{metric}={value} {op} {threshold}"
        signals.append(
            StreamSignal(
                code=code,
                kind=kind,
                metric=metric,
                value=value,
                op=op,
                threshold=threshold,
                reason=reason,
                as_of=as_of,
                source=source,
                window_seconds=cfg.window_for(kind),
                freshness=freshness,
            )
        )
    return StreamSignalEvaluation(
        code=code,
        status="ok",
        as_of=as_of,
        source=source,
        age_seconds=age,
        stale_after_seconds=cfg.stale_after_seconds,
        metrics=metrics,
        signals=tuple(signals),
        skipped=tuple(skipped),
        gaps=tuple(gaps),
    )


# ------------------------------------------------------------ 冷却去重 -----


def cooldown_bucket(at: datetime, cooldown_seconds: int) -> int:
    """把时刻映射为冷却桶号（floor(ts / cooldown)；`cooldown<=0` 视作 1s）。"""
    seconds = max(1, cooldown_seconds)
    return math.floor(_to_cn_aware(at).timestamp() / seconds)


@dataclass(frozen=True, slots=True)
class SignalCooldownSkip:
    code: str
    kind: str
    reason: str
    last_fired_at: datetime
    retry_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "kind": self.kind,
            "reason": self.reason,
            "last_fired_at": _to_cn_aware(self.last_fired_at).isoformat(),
            "retry_at": _to_cn_aware(self.retry_at).isoformat(),
        }


def apply_signal_cooldown(
    signals: Sequence[StreamSignal],
    *,
    now: datetime,
    last_fired: Mapping[tuple[str, str], datetime],
    cooldown_seconds: int,
) -> tuple[list[StreamSignal], list[SignalCooldownSkip]]:
    """按 `(code, kind)` 冷却去重：同键在冷却窗口内不重复触发。

    返回 `(放行信号, 冷却跳过记录)`；不修改入参，调用方按结果更新自己的记录。
    """
    cooldown = timedelta(seconds=max(1, int(cooldown_seconds)))
    now_cn = _to_cn_aware(now)
    emitted: list[StreamSignal] = []
    skipped: list[SignalCooldownSkip] = []
    for signal in signals:
        key = (signal.code, signal.kind)
        previous = last_fired.get(key)
        if previous is not None:
            previous_cn = _to_cn_aware(previous)
            if now_cn - previous_cn < cooldown:
                skipped.append(
                    SignalCooldownSkip(
                        code=signal.code,
                        kind=signal.kind,
                        reason="cooldown",
                        last_fired_at=previous_cn,
                        retry_at=previous_cn + cooldown,
                    )
                )
                continue
        emitted.append(signal)
    return emitted, skipped


def required_signal_kinds(metrics: Sequence[str]) -> frozenset[str]:
    """watch 条件用到的流指标 → 需要租约覆盖的信号种类集合。"""
    kinds: set[str] = set()
    for metric in metrics:
        kinds.update(METRIC_SIGNAL_KINDS.get(metric, frozenset()))
    return frozenset(kinds)


def signal_kind_label(kind: str) -> str:
    """向前端/文档给出的可读标签（术语唯一）。"""
    return {
        "ret_30s_up": "30秒急涨",
        "ret_30s_down": "30秒急跌",
        "ret_60s_up": "60秒急涨",
        "ret_60s_down": "60秒急跌",
        "window_return_up": "窗口急涨",
        "window_return_down": "窗口急跌",
        "volume_surge": "量能放大",
        "book_imbalance_bid": "买盘失衡",
        "book_imbalance_ask": "卖盘失衡",
        "spread_wide": "价差走阔",
    }.get(kind, kind)


__all__ = [
    "METRIC_SIGNAL_KINDS",
    "STREAM_SIGNAL_COOLDOWN_SECONDS",
    "STREAM_SIGNAL_KINDS",
    "STREAM_SIGNAL_STALE_SECONDS",
    "STREAM_SIGNAL_VERSION",
    "STREAM_WATCH_METRICS",
    "SignalCooldownSkip",
    "SignalSkip",
    "StreamSignal",
    "StreamSignalConfig",
    "StreamSignalEvaluation",
    "apply_signal_cooldown",
    "cooldown_bucket",
    "evaluate_stream_signals",
    "required_signal_kinds",
    "signal_kind_label",
]
