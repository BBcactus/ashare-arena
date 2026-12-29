"""行情流只读视图（M2）：有界唤醒摘要 + `stream_read` 数据形状（纯领域，零框架）。

设计稿：`docs/design/agent-realtime-market-stream-research.md` §4.6/4.9/§6.2/§6.3。

两条产品边界（owner 2026-12-24）：

1. **唤醒摘要只是入口快照**：最多 `max_symbols` 只、默认 ≤800 字符，只写有变化/缺失/
   gap 的票；它不是查询上限——agent 需要更多标的、更长窗口或原始短窗时用 `stream_read`。
2. **缺数据不补 0**：拿不到的字段一律 `None` + `features.*` / `*_missing` gap；摘要行里
   明写「缺数据/陈旧」，不让 agent 把「没采到」读成「没变化」。

本模块只读 `QuoteStreamRing`（M1b 真实结构）与 `RingEntry`，不新建第二套行情流；
未来 item 633 的特征层通过 `StreamFeatureProvider` 适配器挂进来，未装配时用内置
基础特征（窗口收益/30s/60s 收益/均价偏离/五档失衡/价差），能独立工作。
"""
from __future__ import annotations

import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Protocol

from app.marketdata.domain.quote_stream import (
    QuoteStreamRing,
    RingEntry,
    StreamBook,
    StreamTick,
)
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import CN_TZ, is_continuous_trading, to_cn, trade_date_of
from app.shared.kernel.trading_rules import normalize_code

logger = logging.getLogger(__name__)

#: 视图/接口形状版本（响应 `fact.view_version` 与摘要 `version` 共用；改动字段时递增）。
STREAM_VIEW_VERSION = "quote_stream_view.v1"
STREAM_FEATURE_VERSION = "stream_features.v1"

# -- stream_read 边界（设计 §4.6 / §6.3；硬编码在领域层，REST/MCP 双端都校验） ----
STREAM_READ_SCHEMA_VERSION = STREAM_VIEW_VERSION
STREAM_READ_DEFAULT_WINDOW_SECONDS = 180
STREAM_READ_MIN_WINDOW_SECONDS = 30
STREAM_READ_MAX_WINDOW_SECONDS = 1800
STREAM_READ_DEFAULT_SAMPLE_SECONDS = 3
#: 窗口 >5 分钟自动降采样到 1 分钟桶（除非显式指定 sample_seconds）。
STREAM_READ_LONG_WINDOW_SECONDS = 300
STREAM_READ_LONG_SAMPLE_SECONDS = 60
STREAM_READ_MAX_CODES = 20
STREAM_READ_MAX_POINTS_PER_CODE = 120
#: 整次响应总点数预算（多代码时自适应放大采样步长，显式写 gap）。
STREAM_READ_MAX_TOTAL_POINTS = 240
STREAM_READ_RAW_MAX_CODES = 3
STREAM_READ_RAW_MAX_WINDOW_SECONDS = 30
STREAM_READ_RAW_MAX_POINTS_PER_CODE = 10
STREAM_READ_STALE_SECONDS = 15.0
STREAM_READ_FIELDS: tuple[str, ...] = ("tick", "book")

# -- 唤醒摘要默认值（Settings 可覆盖；默认 ≤800 字符 / 最多 5 只重点） ------------
STREAM_SUMMARY_MAX_CHARS = 800
STREAM_SUMMARY_MAX_SYMBOLS = 5
STREAM_SUMMARY_WINDOW_SECONDS = 60
STREAM_SUMMARY_CHANGE_PCT = Decimal("0.005")
STREAM_SUMMARY_BOOK_IMBALANCE = Decimal("0.35")
STREAM_SUMMARY_STALE_SECONDS = 15.0
STREAM_SUMMARY_MAX_GAPS = 8


@dataclass(frozen=True, slots=True)
class StreamSummaryConfig:
    """唤醒摘要的可调边界（阈值/重点数/窗口/字数）。"""

    max_chars: int = STREAM_SUMMARY_MAX_CHARS
    max_symbols: int = STREAM_SUMMARY_MAX_SYMBOLS
    window_seconds: int = STREAM_SUMMARY_WINDOW_SECONDS
    change_pct: Decimal = STREAM_SUMMARY_CHANGE_PCT
    book_imbalance: Decimal = STREAM_SUMMARY_BOOK_IMBALANCE
    stale_after_seconds: float = STREAM_SUMMARY_STALE_SECONDS


class StreamFeatureProvider(Protocol):
    """item 633 独立特征层的复用接口（可选）。

    适配器只做纯计算/只读，不写库、不发布事件、不触发唤醒；返回的字典会原样放进
    `features.adapter`，并带 `features.adapter_version`。未装配时视图仍可用内置基础特征。
    """

    version: str

    def compute(
        self,
        *,
        code: str,
        entries: Sequence[RingEntry],
        now: datetime,
    ) -> Mapping[str, Any] | None: ...


# ---------------------------------------------------------------- 小工具 ------


def _q(value: Decimal, places: str = "0.0001") -> Decimal:
    return value.quantize(Decimal(places), rounding=ROUND_HALF_UP)


def _ratio(new: Decimal, old: Decimal) -> Decimal | None:
    if old <= 0:
        return None
    return _q((new - old) / old, "0.000001")


def _to_cn_aware(value: datetime) -> datetime:
    """把测试用的 naive 时间也按上海时区解释（与 shared.kernel.time.to_cn 一致）。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=CN_TZ)
    return to_cn(value)


def _age_seconds(now: datetime, moment: datetime) -> float:
    return max(0.0, (_to_cn_aware(now) - _to_cn_aware(moment)).total_seconds())


def normalize_stream_code(raw: object) -> str | None:
    """归一 6 位 A 股代码；非法返回 None（由调用方给显式 gap，不静默丢）。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        code = normalize_code(text)
    except (InvalidArgument, TypeError, ValueError):
        return None
    return code if len(code) == 6 and code.isdigit() else None


def normalize_codes(codes: Sequence[str]) -> tuple[list[str], list[str]]:
    """去重保序；返回 `(valid, invalid)` 两个列表，invalid 原样返回供 gap 展示。"""
    valid: list[str] = []
    invalid: list[str] = []
    seen: set[str] = set()
    for raw in codes:
        code = normalize_stream_code(raw)
        if code is None:
            invalid.append(str(raw))
            continue
        if code not in seen:
            seen.add(code)
            valid.append(code)
    return valid, invalid


# ------------------------------------------------------------- 派生特征 ------


def _latest_before(
    ticks: Sequence[StreamTick], target: datetime
) -> StreamTick | None:
    """取 `as_of <= target` 的最后一拍（as_of 单调时等价于时间回溯）。"""
    found: StreamTick | None = None
    target_cn = _to_cn_aware(target)
    for tick in ticks:
        if _to_cn_aware(tick.as_of) <= target_cn:
            found = tick
        else:
            break
    return found


def _compute_features(
    window_entries: Sequence[RingEntry],
    feature_entries: Sequence[RingEntry],
    *,
    feature_provider: StreamFeatureProvider | None = None,
    code: str = "",
    now: datetime | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """算基础特征；拿不到的写 `None` 并标 `features.<name>:<why>`，不填 0。"""
    ticks = [entry.tick for entry in window_entries if entry.tick is not None]
    all_ticks = [entry.tick for entry in feature_entries if entry.tick is not None]
    books = [entry.book for entry in window_entries if entry.book is not None]
    gaps: list[str] = []

    latest = ticks[-1] if ticks else None
    features: dict[str, Any] = {
        "price": latest.price if latest else None,
        "change_pct": latest.change_pct if latest else None,
        "avg_price": latest.avg_price if latest else None,
        "high": max((t.price for t in ticks), default=None),
        "low": min((t.price for t in ticks), default=None),
        "window_return": None,
        "ret_30s": None,
        "ret_60s": None,
        "volume_delta": None,
        "amount_delta": None,
        "vwap": None,
        "vwap_dev": None,
        "book_imbalance": None,
        "book_imbalance_change": None,
        "spread_bps": None,
        "as_of": latest.as_of if latest else None,
        "version": STREAM_FEATURE_VERSION,
    }

    if len(ticks) >= 2:
        features["window_return"] = _ratio(ticks[-1].price, ticks[0].price)
        volume_delta = ticks[-1].volume - ticks[0].volume
        amount_delta = ticks[-1].amount - ticks[0].amount
        if volume_delta < 0 or amount_delta < 0:
            gaps.append("features.volume_reset")
        else:
            features["volume_delta"] = volume_delta
            features["amount_delta"] = amount_delta
            if volume_delta > 0:
                vwap = _q(amount_delta / Decimal(volume_delta), "0.0001")
                features["vwap"] = vwap
                features["vwap_dev"] = _ratio(ticks[-1].price, vwap)
            else:
                gaps.append("features.vwap:no_volume_delta")
    else:
        gaps.append("features.window_return:not_enough_ticks")

    # 30s/60s 收益允许用窗口前的额外回看拍（摘要会多带 60s 回看；stream_read 窗口不足时诚实 null）。
    source_ticks = all_ticks or ticks
    if source_ticks:
        last_tick = source_ticks[-1]
        for seconds, key in ((30, "ret_30s"), (60, "ret_60s")):
            baseline = _latest_before(
                source_ticks, last_tick.as_of - timedelta(seconds=seconds)
            )
            if baseline is None:
                gaps.append(f"features.{key}:window_short")
            else:
                features[key] = _ratio(last_tick.price, baseline.price)
    else:
        gaps.extend(["features.ret_30s:no_ticks", "features.ret_60s:no_ticks"])

    if books:
        last_book = books[-1]
        features["book_imbalance"] = last_book.imbalance
        features["spread_bps"] = last_book.spread_bps
        first_imbalance = books[0].imbalance
        if first_imbalance is not None and last_book.imbalance is not None:
            features["book_imbalance_change"] = round(
                last_book.imbalance - first_imbalance, 4
            )
    else:
        gaps.extend(["features.book_imbalance:no_book", "features.spread_bps:no_book"])

    if feature_provider is not None and now is not None:
        try:
            extra = feature_provider.compute(
                code=code, entries=feature_entries, now=now
            )
        except Exception as exc:  # noqa: BLE001 — 可选特征层失败不能拖垮读取
            logger.warning("行情流特征适配器失败 code=%s err=%s", code, exc)
            gaps.append(f"features.adapter_failed:{type(exc).__name__}")
        else:
            if extra is not None:
                features["adapter"] = dict(extra)
                features["adapter_version"] = str(feature_provider.version)
    return features, gaps


# ----------------------------------------------------------- 单只读视图 ------


def _tick_payload(tick: StreamTick) -> dict[str, Any]:
    return {
        "code": tick.code,
        "price": tick.price,
        "change_pct": tick.change_pct,
        "volume": tick.volume,
        "amount": tick.amount,
        "avg_price": tick.avg_price,
        "open": tick.open,
        "high": tick.high,
        "low": tick.low,
        "prev_close": tick.prev_close,
        "limit_up": tick.limit_up,
        "limit_down": tick.limit_down,
        "as_of": tick.as_of,
        "source": tick.source,
    }


def _book_payload(book: StreamBook) -> dict[str, Any]:
    return {
        "code": book.code,
        "as_of": book.as_of,
        "source": book.source,
        "bids": [{"price": level.price, "qty": level.qty} for level in book.bids],
        "asks": [{"price": level.price, "qty": level.qty} for level in book.asks],
        "best_bid": book.best_bid.price if book.best_bid else None,
        "best_bid_qty": book.best_bid.qty if book.best_bid else None,
        "best_ask": book.best_ask.price if book.best_ask else None,
        "best_ask_qty": book.best_ask.qty if book.best_ask else None,
        "spread_bps": book.spread_bps,
        "imbalance": book.imbalance,
    }


def _aggregate_point(
    entries: Sequence[RingEntry], *, fields: tuple[str, ...]
) -> dict[str, Any]:
    """把同一采样桶内的拍聚合成一个紧凑点（首末/高/低/量额差/最新五档）。"""
    first, last = entries[0], entries[-1]
    point: dict[str, Any] = {
        "start": first.as_of,
        "end": last.as_of,
        "seq_first": first.seq,
        "seq_last": last.seq,
        "samples": len(entries),
    }
    gaps: list[str] = []
    if "tick" in fields:
        ticks = [entry.tick for entry in entries if entry.tick is not None]
        if ticks:
            volume_delta = ticks[-1].volume - ticks[0].volume
            amount_delta = (
                ticks[-1].amount - ticks[0].amount
                if ticks[-1].amount is not None and ticks[0].amount is not None
                else None
            )
            vwap = None
            if volume_delta > 0 and amount_delta is not None and amount_delta >= 0:
                vwap = _q(amount_delta / Decimal(volume_delta), "0.0001")
            if volume_delta < 0 or (amount_delta is not None and amount_delta < 0):
                gaps.append("volume_reset")
                volume_delta = None
                amount_delta = None
            point.update(
                {
                    "price_open": ticks[0].price,
                    "price": ticks[-1].price,
                    "price_high": max(tick.price for tick in ticks),
                    "price_low": min(tick.price for tick in ticks),
                    "change_pct": ticks[-1].change_pct,
                    "volume_delta": volume_delta,
                    "amount_delta": amount_delta,
                    "vwap": vwap,
                }
            )
        else:
            gaps.append("tick_missing")
            point.update(
                {
                    "price_open": None,
                    "price": None,
                    "price_high": None,
                    "price_low": None,
                    "change_pct": None,
                    "volume_delta": None,
                    "amount_delta": None,
                    "vwap": None,
                }
            )
    if "book" in fields:
        books = [entry.book for entry in entries if entry.book is not None]
        if books:
            last_book = books[-1]
            point.update(
                {
                    "best_bid": last_book.best_bid.price if last_book.best_bid else None,
                    "best_bid_qty": last_book.best_bid.qty if last_book.best_bid else None,
                    "best_ask": last_book.best_ask.price if last_book.best_ask else None,
                    "best_ask_qty": last_book.best_ask.qty if last_book.best_ask else None,
                    "book_imbalance": last_book.imbalance,
                    "spread_bps": last_book.spread_bps,
                }
            )
        else:
            gaps.append("book_missing")
            point.update(
                {
                    "best_bid": None,
                    "best_bid_qty": None,
                    "best_ask": None,
                    "best_ask_qty": None,
                    "book_imbalance": None,
                    "spread_bps": None,
                }
            )
    if gaps:
        point["gaps"] = gaps
    return point


def _bucket_points(
    entries: Sequence[RingEntry],
    *,
    window_start: datetime,
    step_seconds: int,
    fields: tuple[str, ...],
) -> list[dict[str, Any]]:
    buckets: dict[int, list[RingEntry]] = {}
    start_cn = _to_cn_aware(window_start)
    for entry in entries:
        delta = (_to_cn_aware(entry.as_of) - start_cn).total_seconds()
        index = max(0, int(delta // step_seconds))
        buckets.setdefault(index, []).append(entry)
    return [
        _aggregate_point(buckets[index], fields=fields) for index in sorted(buckets)
    ]


def choose_sample_seconds(
    *,
    window_seconds: int,
    code_count: int,
    requested: int | None,
    raw: bool,
) -> tuple[int | None, str | None]:
    """定采样步长；返回 `(effective, downsample_reason)`。

    - `raw=True` 不聚合（返回 None）；
    - 未显式给步长：≤5 分钟 3 秒、>5 分钟 60 秒（设计 §4.6）；
    - 再按每只 ≤120 点、整次 ≤240 点预算自适应放大，并显式返回原因（不静默丢）。
    """
    if raw:
        return None, None
    base = (
        requested
        if requested is not None
        else (
            STREAM_READ_LONG_SAMPLE_SECONDS
            if window_seconds > STREAM_READ_LONG_WINDOW_SECONDS
            else STREAM_READ_DEFAULT_SAMPLE_SECONDS
        )
    )
    effective = max(int(base), STREAM_READ_DEFAULT_SAMPLE_SECONDS)
    reason = "long_window" if requested is None and window_seconds > STREAM_READ_LONG_WINDOW_SECONDS else None
    per_code_budget = math.ceil(
        window_seconds / STREAM_READ_MAX_POINTS_PER_CODE
    )
    total_budget = math.ceil(
        window_seconds * max(1, code_count) / STREAM_READ_MAX_TOTAL_POINTS
    )
    reason = None
    if requested is None and window_seconds > STREAM_READ_LONG_WINDOW_SECONDS:
        reason = "long_window"
    effective = max(effective, per_code_budget, total_budget)
    # 对齐到 3 秒拍（四舍五入向上），避免出现半拍桶。
    effective = max(
        STREAM_READ_DEFAULT_SAMPLE_SECONDS,
        math.ceil(effective / STREAM_READ_DEFAULT_SAMPLE_SECONDS)
        * STREAM_READ_DEFAULT_SAMPLE_SECONDS,
    )
    if effective > base:
        reason = "total_point_budget"
    return effective, reason


def build_stream_code_view(
    ring: QuoteStreamRing,
    code: str,
    *,
    now: datetime,
    window_seconds: int = STREAM_READ_DEFAULT_WINDOW_SECONDS,
    fields: tuple[str, ...] = STREAM_READ_FIELDS,
    raw: bool = False,
    sample_seconds: int | None = None,
    stale_after_seconds: float = STREAM_READ_STALE_SECONDS,
    feature_lookback_seconds: int = 0,
    feature_provider: StreamFeatureProvider | None = None,
) -> dict[str, Any]:
    """构建单只代码的窗口视图（raw 或聚合点 + 派生特征 + 新鲜度/gap/seq）。"""
    now_cn = _to_cn_aware(now)
    window_end = now_cn
    window_start = now_cn - timedelta(seconds=window_seconds)
    all_entries = ring.series(code)
    entries = [
        entry
        for entry in all_entries
        if window_start <= _to_cn_aware(entry.as_of) <= window_end
    ]
    feature_start = window_start - timedelta(seconds=max(0, feature_lookback_seconds))
    feature_entries = [
        entry
        for entry in all_entries
        if feature_start <= _to_cn_aware(entry.as_of) <= window_end
    ]
    frames = ring.frames_between(window_start, window_end)
    effective_step, downsample_reason = choose_sample_seconds(
        window_seconds=window_seconds,
        code_count=1,
        requested=sample_seconds,
        raw=raw,
    )

    gaps: list[str] = []
    if raw:
        points: list[dict[str, Any]] = []
        for entry in entries:
            point: dict[str, Any] = {
                "seq": entry.seq,
                "ts": entry.ts,
                "as_of": entry.as_of,
            }
            point_gaps: list[str] = []
            if "tick" in fields:
                point["tick"] = _tick_payload(entry.tick) if entry.tick else None
                if entry.tick is None:
                    point_gaps.append("tick_missing")
            if "book" in fields:
                point["book"] = _book_payload(entry.book) if entry.book else None
                if entry.book is None:
                    point_gaps.append("book_missing")
            if point_gaps:
                point["gaps"] = point_gaps
            points.append(point)
    else:
        points = _bucket_points(
            entries,
            window_start=window_start,
            step_seconds=effective_step or STREAM_READ_DEFAULT_SAMPLE_SECONDS,
            fields=fields,
        )
        if downsample_reason:
            gaps.append(f"downsampled:{downsample_reason}:{effective_step}s")

    # 缺口：无数据 / 帧级 gap / 跳 seq / 尾部缺拍 / 陈旧。
    if not entries:
        gaps.append(f"no_data:{code}")
    frame_gaps: list[str] = []
    for meta in frames:
        for gap in meta.gaps:
            if gap.code not in (None, code):
                continue
            label = gap.reason + (f":{gap.detail}" if gap.detail else "")
            if label not in frame_gaps:
                frame_gaps.append(label)
    gaps.extend(f"frame_gap:{label}" for label in frame_gaps[:6])

    seqs = sorted({entry.seq for entry in entries})
    last_seq = ring.last_seq
    missing_frames = 0
    if seqs:
        first_seq, latest_seq = seqs[0], seqs[-1]
        span = latest_seq - first_seq + 1
        missing_frames = max(0, span - len(seqs))
        if last_seq is not None and last_seq > latest_seq:
            missing_frames += last_seq - latest_seq
        if missing_frames:
            gaps.append(f"seq_gap:{code}:{missing_frames}")
    else:
        first_seq = None
        latest_seq = None
    expected_frames = len(frames) if frames else max(
        0, window_seconds // STREAM_READ_DEFAULT_SAMPLE_SECONDS + 1
    )

    latest_entry = entries[-1] if entries else None
    latest_as_of = latest_entry.as_of if latest_entry else None
    age = _age_seconds(now_cn, latest_as_of) if latest_as_of else None
    if latest_as_of is None:
        freshness_status = "missing"
    elif age is not None and age > stale_after_seconds:
        freshness_status = "stale"
        gaps.append(f"stale:{code}:age={age:.0f}s")
    else:
        freshness_status = "fresh"
    freshness = {
        "status": freshness_status,
        "age_seconds": round(age, 2) if age is not None else None,
        "stale_after_seconds": stale_after_seconds,
        "as_of": latest_as_of,
    }

    features, feature_gaps = _compute_features(
        entries,
        feature_entries,
        feature_provider=feature_provider,
        code=code,
        now=now_cn,
    )
    gaps.extend(feature_gaps)

    source = None
    if latest_entry is not None:
        if latest_entry.tick is not None:
            source = latest_entry.tick.source
        elif latest_entry.book is not None:
            source = latest_entry.book.source
    if source is None and frames:
        source = frames[-1].source

    return {
        "code": code,
        "source": source,
        "as_of": latest_as_of,
        "window_start": window_start,
        "window_end": window_end,
        "window_seconds": window_seconds,
        "fields": list(fields),
        "raw": raw,
        "sample_seconds": None if raw else (effective_step or STREAM_READ_DEFAULT_SAMPLE_SECONDS),
        "downsampled_reason": downsample_reason,
        "freshness": freshness,
        "seq": {
            "first": first_seq,
            "last": latest_seq,
            "ring_last": last_seq,
            "missing_frames": missing_frames,
            "expected_frames": expected_frames,
            "frame_count": len(entries),
        },
        "points": points,
        "features": features,
        "gaps": _dedupe(gaps),
    }


def _dedupe(values: Sequence[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


# ----------------------------------------------------------- 全局市场视图 ----


def build_stream_market_view(
    ring: QuoteStreamRing | None,
    *,
    now: datetime,
    window_seconds: int = STREAM_READ_DEFAULT_WINDOW_SECONDS,
    stale_after_seconds: float = STREAM_READ_STALE_SECONDS,
) -> dict[str, Any]:
    """market/global 入口：只回聚合计数与时点，不列其他 agent 范围里的代码。"""
    now_cn = _to_cn_aware(now)
    window_start = now_cn - timedelta(seconds=window_seconds)
    if ring is None:
        return {
            "status": "no_data",
            "reason": "行情流未启用或 ring 未装配",
            "window_start": window_start,
            "window_end": now_cn,
            "window_seconds": window_seconds,
            "ring": None,
            "freshness": {"status": "missing", "age_seconds": None},
            "gaps": ["stream_disabled"],
            "view_version": STREAM_VIEW_VERSION,
        }
    frames = ring.frames_between(window_start, now_cn)
    last_frame = ring.last_frame
    codes_in_window = 0
    latest_as_of: datetime | None = None
    for code in ring.codes:
        entries = [
            entry
            for entry in ring.series(code)
            if window_start <= _to_cn_aware(entry.as_of) <= now_cn
        ]
        if entries:
            codes_in_window += 1
            moment = entries[-1].as_of
            if latest_as_of is None or _to_cn_aware(moment) > _to_cn_aware(latest_as_of):
                latest_as_of = moment
    if latest_as_of is None and last_frame is not None:
        latest_as_of = last_frame.as_of
    age = _age_seconds(now_cn, latest_as_of) if latest_as_of else None
    if latest_as_of is None:
        freshness = {"status": "missing", "age_seconds": None}
    elif age is not None and age > stale_after_seconds:
        freshness = {"status": "stale", "age_seconds": round(age, 2)}
    else:
        freshness = {"status": "fresh", "age_seconds": round(age or 0.0, 2)}
    freshness["stale_after_seconds"] = stale_after_seconds
    freshness["as_of"] = latest_as_of

    gaps: list[str] = []
    if ring.last_seq is None:
        gaps.append("ring_empty")
    gap_counts: dict[str, int] = {}
    for meta in frames:
        for gap in meta.gaps:
            gap_counts[gap.reason] = gap_counts.get(gap.reason, 0) + 1
    seqs = [meta.seq for meta in frames]
    missing_frames = 0
    if seqs and ring.last_seq is not None:
        missing_frames = max(0, (ring.last_seq - seqs[0] + 1) - len(set(seqs)))
    if missing_frames:
        gaps.append(f"seq_gap:{missing_frames}")
        gap_counts["seq_gap"] = missing_frames
    if latest_as_of is None:
        gaps.append("no_data")
    elif freshness["status"] == "stale":
        gaps.append(f"stale:age={age:.0f}s")

    return {
        "status": "ok" if latest_as_of is not None else "no_data",
        "reason": "" if latest_as_of is not None else "窗口内没有任何行情流拍",
        "source": last_frame.source if last_frame else None,
        "as_of": latest_as_of,
        "trade_date": ring.trade_date,
        "last_seq": ring.last_seq,
        "ring": {
            "symbols": len(ring.codes),
            "symbols_with_data_in_window": codes_in_window,
            "entries": len(ring),
            "capacity": ring.capacity,
            "frames_retained": len(ring.frames),
        },
        "window_start": window_start,
        "window_end": now_cn,
        "window_seconds": window_seconds,
        "seq": {
            "first_in_window": seqs[0] if seqs else None,
            "last_in_window": seqs[-1] if seqs else None,
            "ring_last": ring.last_seq,
            "frames_in_window": len(frames),
            "missing_frames": missing_frames,
        },
        "freshness": freshness,
        "gap_counts": gap_counts,
        "gaps": _dedupe(gaps),
        "view_version": STREAM_VIEW_VERSION,
    }


# ------------------------------------------------------------- 唤醒摘要 -----


def _fmt_price(value: object) -> str:
    if value is None:
        return "—"
    try:
        return f"{Decimal(str(value)):.2f}"
    except Exception:  # noqa: BLE001
        return "—"


def _fmt_pct(value: object, *, signed: bool = True) -> str:
    if value is None:
        return "—"
    try:
        pct = Decimal(str(value)) * 100
    except Exception:  # noqa: BLE001
        return "—"
    return f"{pct:+.2f}%" if signed else f"{pct:.2f}%"


def _fmt_signed(value: object, places: int = 2) -> str:
    if value is None:
        return "—"
    try:
        number = Decimal(str(value))
    except Exception:  # noqa: BLE001
        return "—"
    return f"{number:+.{places}f}"


def _fmt_volume(value: object) -> str:
    if value is None:
        return "—"
    try:
        number = int(value)
    except Exception:  # noqa: BLE001
        return "—"
    sign = "+" if number > 0 else ""
    if abs(number) >= 100_000_000:
        return f"{sign}{number / 100_000_000:.1f}亿股"
    if abs(number) >= 10_000:
        return f"{sign}{number / 10_000:.1f}万股"
    return f"{sign}{number}股"


def _fmt_clock(value: object) -> str:
    if isinstance(value, datetime):
        return _to_cn_aware(value).strftime("%H:%M:%S")
    return "—"


def _freshness_word(freshness: Mapping[str, Any] | None) -> str:
    status = (freshness or {}).get("status")
    if status == "fresh":
        return "新鲜"
    if status == "stale":
        age = (freshness or {}).get("age_seconds")
        return f"陈旧 {float(age or 0):.0f}s" if age is not None else "陈旧"
    return "缺数据"


def _summary_gap_label(gap: str) -> str:
    """摘要把 gap 压成短标签（完整明细在 stream_read 响应里）。"""
    if gap.startswith("frame_gap:"):
        return gap[len("frame_gap:") :].split(":", 1)[0]
    if gap.startswith("stale:"):
        return gap.split(":")[0]
    if gap.startswith("features."):
        return "特征不足"
    return gap


def _fit_summary_lines(lines: list[str], max_chars: int) -> list[str]:
    """按字符上限装行：超了从后往前丢并显式写截断，最后硬截兜底。"""
    if max_chars <= 0:
        return []
    marker = "- …摘要超上限已截断，完整数据用 stream_read"
    kept = list(lines)
    original = "\n".join(lines)
    while kept and len("\n".join(kept)) + 1 + len(marker) > max_chars:
        kept.pop()
    if not kept:
        return [marker[:max_chars]]
    text = "\n".join(kept)
    if text != original and len(text) + 1 + len(marker) <= max_chars:
        text = f"{text}\n{marker}"
    if len(text) > max_chars:
        text = text[: max(0, max_chars - 1)] + "…"
    return text.split("\n")


def _decimal_or_none(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _summary_alerts(view: Mapping[str, Any], config: StreamSummaryConfig) -> list[str]:
    """按可配置阈值标出值得 agent 深入看的异常（阈值为 ratio / 失衡绝对值）。"""
    features = view.get("features") or {}
    alerts: list[str] = []
    for key, threshold, label in (
        ("window_return", config.change_pct, "窗内异动"),
        ("change_pct", config.change_pct, "涨跌幅异动"),
    ):
        value = _decimal_or_none(features.get(key))
        if value is not None and abs(value) >= threshold:
            alerts.append(label)
    imbalance = _decimal_or_none(features.get("book_imbalance"))
    if imbalance is not None and abs(imbalance) >= config.book_imbalance:
        alerts.append("五档失衡")
    return alerts


def _summary_symbol_line(
    view: Mapping[str, Any], config: StreamSummaryConfig
) -> str:
    features = view.get("features") or {}
    freshness = view.get("freshness") or {}
    code = view.get("code")
    if freshness.get("status") == "missing":
        return f"- {code} 缺数据（窗口内无拍；非 0）"
    parts = [
        f"{code} {_fmt_price(features.get('price'))} {_fmt_pct(features.get('change_pct'))}",
    ]
    alerts = _summary_alerts(view, config)
    if alerts:
        parts.append("异动:" + "/".join(alerts))
    if features.get("window_return") is not None:
        parts.append(f"{config.window_seconds}s {_fmt_pct(features.get('window_return'))}")
    if features.get("ret_30s") is not None:
        parts.append(f"30s {_fmt_pct(features.get('ret_30s'))}")
    if features.get("volume_delta") is not None:
        parts.append(f"量Δ {_fmt_volume(features.get('volume_delta'))}")
    if features.get("book_imbalance") is not None:
        parts.append(f"失衡 {_fmt_signed(features.get('book_imbalance'))}")
    if features.get("spread_bps") is not None:
        parts.append(f"价差 {features.get('spread_bps')}bp")
    if freshness.get("status") != "fresh":
        parts.append(_freshness_word(freshness))
    gap_labels = [
        _summary_gap_label(gap)
        for gap in (view.get("gaps") or [])
        if str(gap).startswith(("no_data", "seq_gap", "frame_gap", "stale"))
    ]
    if gap_labels:
        parts.append("缺:" + "/".join(dict.fromkeys(gap_labels))[:40])
    return "- " + "｜".join(parts)


def _summary_interest_key(
    view: Mapping[str, Any], config: StreamSummaryConfig
) -> tuple[int, int, float, float, str]:
    """排序重点：先缺失/陈旧（必须让 agent 知道），再阈值异动/幅度，最后失衡与代码。"""
    freshness = view.get("freshness") or {}
    features = view.get("features") or {}
    missing_rank = 0 if freshness.get("status") != "fresh" else 1
    alert_rank = 0 if _summary_alerts(view, config) else 1
    try:
        ret = abs(float(features.get("window_return") or 0))
    except (TypeError, ValueError):
        ret = 0.0
    try:
        change = abs(float(features.get("change_pct") or 0))
    except (TypeError, ValueError):
        change = 0.0
    try:
        imbalance = abs(float(features.get("book_imbalance") or 0))
    except (TypeError, ValueError):
        imbalance = 0.0
    return (missing_rank, alert_rank, -(ret + change), -imbalance, str(view.get("code") or ""))


def _summary_status_lines(
    status: str,
    reason: str,
    ring: QuoteStreamRing | None,
    *,
    now: datetime,
    config: StreamSummaryConfig,
) -> list[str]:
    if status == "disabled":
        return ["- 行情流：未启用；本次无行情流入口快照，行情可用 quote_get 查"]
    if status == "unavailable":
        return [f"- 行情流：摘要暂不可用（{reason or '无原因'}）；不影响本轮唤醒"]
    if status == "scope_unavailable":
        return ["- 行情流：重点标的范围暂不可用；不影响本轮唤醒，可显式用 stream_read"]
    if status == "outside_trading":
        last_frame = ring.last_frame if ring is not None else None
        if last_frame is not None:
            age = _age_seconds(now, last_frame.as_of)
            return [
                (
                    "- 行情流：非连续竞价时段，无实时摘要"
                    f"（最近快照 {_fmt_clock(last_frame.as_of)}，已过期 {age:.0f}s，"
                    f"来源 {last_frame.source}）；盘中或需要时用 stream_read"
                )
            ]
        return ["- 行情流：非连续竞价时段，暂无实时快照；盘中或需要时用 stream_read"]
    if status == "no_data":
        return [f"- 行情流：无数据（{reason or '采集尚未产生拍'}，非 0）；稍后重试"]
    return [f"- 行情流：{reason or '暂无可用摘要'}"]


def build_stream_summary(
    ring: QuoteStreamRing | None,
    *,
    now: datetime,
    focus_codes: Sequence[str] = (),
    enabled: bool = True,
    in_trading_session: bool | None = None,
    config: StreamSummaryConfig | None = None,
    scope_error: str | None = None,
    feature_provider: StreamFeatureProvider | None = None,
    extra_gaps: Sequence[str] = (),
) -> dict[str, Any]:
    """装配有界唤醒摘要（纯函数；任何情况下都返回可渲染的 dict，不抛异常）。

    `in_trading_session=None` 时用墙钟时段 + 交易日粗判（不查库）；组合根可先按日历
    判断后传入。摘要 `lines` 永远 ≤ `config.max_chars`；`status` 明确原因。
    """
    cfg = config or StreamSummaryConfig()
    now_cn = _to_cn_aware(now)
    if in_trading_session is None:
        session_open = is_continuous_trading(now_cn) and is_trading_day(
            trade_date_of(now_cn)
        )
    else:
        session_open = in_trading_session
    base: dict[str, Any] = {
        "status": "ok",
        "reason": "",
        "source": None,
        "as_of": None,
        "trade_date": None,
        "last_seq": None,
        "window_seconds": cfg.window_seconds,
        "max_chars": cfg.max_chars,
        "max_symbols": cfg.max_symbols,
        "focus_symbols": 0,
        "shown_symbols": 0,
        "symbols": [],
        "hidden_symbols": [],
        "freshness": {
            "status": "missing",
            "age_seconds": None,
            "stale_after_seconds": cfg.stale_after_seconds,
            "as_of": None,
        },
        "gaps": [],
        "lines": [],
        "version": STREAM_READ_SCHEMA_VERSION,
    }
    if not enabled:
        base.update(
            status="disabled",
            reason="行情流未启用",
            gaps=["stream_disabled"],
        )
        base["lines"] = _fit_summary_lines(
            _summary_status_lines("disabled", "行情流未启用", ring, now=now_cn, config=cfg),
            cfg.max_chars,
        )
        return base
    if ring is None:
        base.update(status="no_data", reason="行情流容器未装配", gaps=["ring_unavailable"])
        base["lines"] = _fit_summary_lines(
            _summary_status_lines("no_data", "行情流容器未装配", ring, now=now_cn, config=cfg),
            cfg.max_chars,
        )
        return base

    last_frame = ring.last_frame
    global_as_of = last_frame.as_of if last_frame is not None else None
    source = last_frame.source if last_frame is not None else None
    if global_as_of is not None:
        age = _age_seconds(now_cn, global_as_of)
        freshness = {
            "status": "fresh" if age <= cfg.stale_after_seconds else "stale",
            "age_seconds": round(age, 2),
            "stale_after_seconds": cfg.stale_after_seconds,
            "as_of": global_as_of,
        }
    else:
        freshness = {
            "status": "missing",
            "age_seconds": None,
            "stale_after_seconds": cfg.stale_after_seconds,
            "as_of": None,
        }
    base.update(
        source=source,
        as_of=global_as_of,
        trade_date=ring.trade_date,
        last_seq=ring.last_seq,
        freshness=freshness,
    )
    global_gaps: list[str] = [str(gap) for gap in extra_gaps if gap]
    if ring.last_seq is None or last_frame is None:
        global_gaps.append("no_data")
    elif freshness["status"] == "stale":
        global_gaps.append(f"stale:age={freshness['age_seconds']:.0f}s")

    if not session_open:
        base.update(status="outside_trading", reason="非连续竞价时段", gaps=global_gaps)
        base["lines"] = _fit_summary_lines(
            _summary_status_lines(
                "outside_trading", "非连续竞价时段", ring, now=now_cn, config=cfg
            ),
            cfg.max_chars,
        )
        return base
    if scope_error:
        base.update(
            status="scope_unavailable", reason=scope_error, gaps=[*global_gaps, "scope_unavailable"]
        )
        base["lines"] = _fit_summary_lines(
            _summary_status_lines(
                "scope_unavailable", scope_error, ring, now=now_cn, config=cfg
            ),
            cfg.max_chars,
        )
        return base
    if ring.last_seq is None or last_frame is None:
        base.update(
            status="no_data",
            reason="采集尚未产生拍或 ring 为空",
            gaps=global_gaps,
        )
        base["lines"] = _fit_summary_lines(
            _summary_status_lines(
                "no_data", "采集尚未产生拍或 ring 为空", ring, now=now_cn, config=cfg
            ),
            cfg.max_chars,
        )
        return base

    valid_focus, _invalid = normalize_codes(focus_codes)
    # 只保留本 agent 范围内、且不超摘要重点数的候选；先浅算再排序。
    invalid_codes = [str(c) for c in focus_codes if normalize_stream_code(c) is None]
    focus_gaps = [f"invalid_codes:{','.join(invalid_codes[:3])}"] if invalid_codes else []
    if not valid_focus:
        base.update(
            status="no_focus",
            reason="无重点标的（本 agent 无持仓/在途委托/自选）",
            gaps=[*global_gaps, *focus_gaps],
        )
        lines = [
            (
                "- 行情流：无重点标的（本 agent 无持仓/在途委托/自选）；"
                "需要时用 stream_read(codes=...) 查任意标的"
            )
        ]
        if global_as_of is not None:
            lines[0] = (
                f"- 行情流：来源 {source or '—'} as_of {_fmt_clock(global_as_of)} "
                f"seq {ring.last_seq}｜无重点标的（本 agent 无持仓/在途委托/自选）；"
                "需要时用 stream_read(codes=...) 查任意标的"
            )
        base["lines"] = _fit_summary_lines(lines, cfg.max_chars)
        return base

    views: list[dict[str, Any]] = []
    for code in valid_focus:
        try:
            view = build_stream_code_view(
                ring,
                code,
                now=now_cn,
                window_seconds=cfg.window_seconds,
                fields=STREAM_READ_FIELDS,
                raw=False,
                sample_seconds=None,
                stale_after_seconds=cfg.stale_after_seconds,
                feature_lookback_seconds=60,
                feature_provider=feature_provider,
            )
        except Exception as exc:  # noqa: BLE001 — 单只异常不拖垮摘要
            logger.warning("行情流摘要单只构建失败 code=%s err=%s", code, exc)
            continue
        views.append(view)
    views.sort(key=lambda view: _summary_interest_key(view, cfg))
    shown = views[: cfg.max_symbols]
    hidden = views[cfg.max_symbols :]

    gap_values: list[str] = [*global_gaps, *focus_gaps]
    for view in views:
        gap_values.extend(str(g) for g in (view.get("gaps") or []))
    gaps = _dedupe(gap_values)
    if len(gaps) > STREAM_SUMMARY_MAX_GAPS:
        gaps = [*gaps[: STREAM_SUMMARY_MAX_GAPS - 1], f"…另{len(gaps) - STREAM_SUMMARY_MAX_GAPS + 1}项"]

    freshness_word = _freshness_word(freshness)
    alert_count = sum(1 for view in views if _summary_alerts(view, cfg))
    meta_line = (
        f"- 行情流入口快照（非查询上限）：来源 {source or '—'}，"
        f"as_of {_fmt_clock(global_as_of)}，{freshness_word}，seq {ring.last_seq}，"
        f"窗口 {cfg.window_seconds}s；重点 {len(shown)}/{len(views)} 只"
        + (f"（异动 {alert_count}）" if alert_count else "")
        + "；更多/更长窗口/原始短窗用 stream_read"
    )
    lines = [meta_line]
    lines.extend(_summary_symbol_line(view, cfg) for view in shown)
    if hidden:
        hidden_preview = "、".join(str(v.get("code")) for v in hidden[:5])
        suffix = "…" if len(hidden) > 5 else ""
        lines.append(
            f"- 另有 {len(hidden)} 只重点未展示（{hidden_preview}{suffix}）；"
            "用 stream_read(codes=...) 查看"
        )
    if gaps:
        lines.append("- 缺口：" + "；".join(gaps[:STREAM_SUMMARY_MAX_GAPS]))

    base.update(
        symbol_views=shown,
        symbols=[
            {
                "code": view["code"],
                "price": view["features"].get("price"),
                "change_pct": view["features"].get("change_pct"),
                "window_return": view["features"].get("window_return"),
                "ret_30s": view["features"].get("ret_30s"),
                "volume_delta": view["features"].get("volume_delta"),
                "book_imbalance": view["features"].get("book_imbalance"),
                "spread_bps": view["features"].get("spread_bps"),
                "alerts": _summary_alerts(view, cfg),
                "freshness": view["freshness"],
                "gaps": view["gaps"],
                "as_of": view["as_of"],
                "source": view["source"],
            }
            for view in shown
        ],
        focus_symbols=len(views),
        shown_symbols=len(shown),
        hidden_symbols=[str(v.get("code")) for v in hidden],
        gaps=gaps,
        lines=_fit_summary_lines(lines, cfg.max_chars),
    )
    return base


def summary_payload_for_item(summary: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """回执里只带 prompt 真正需要的字段（不含 `symbol_views` 等内部明细）。"""
    if not isinstance(summary, Mapping):
        return None
    keys = (
        "status",
        "reason",
        "source",
        "as_of",
        "trade_date",
        "last_seq",
        "window_seconds",
        "max_chars",
        "max_symbols",
        "focus_symbols",
        "shown_symbols",
        "freshness",
        "symbols",
        "hidden_symbols",
        "gaps",
        "lines",
        "version",
    )
    return {key: summary.get(key) for key in keys if key in summary}


__all__ = [
    "STREAM_FEATURE_VERSION",
    "STREAM_READ_DEFAULT_SAMPLE_SECONDS",
    "STREAM_READ_DEFAULT_WINDOW_SECONDS",
    "STREAM_READ_FIELDS",
    "STREAM_READ_LONG_SAMPLE_SECONDS",
    "STREAM_READ_LONG_WINDOW_SECONDS",
    "STREAM_READ_MAX_CODES",
    "STREAM_READ_MAX_POINTS_PER_CODE",
    "STREAM_READ_MAX_TOTAL_POINTS",
    "STREAM_READ_MAX_WINDOW_SECONDS",
    "STREAM_READ_MIN_WINDOW_SECONDS",
    "STREAM_READ_RAW_MAX_CODES",
    "STREAM_READ_RAW_MAX_POINTS_PER_CODE",
    "STREAM_READ_RAW_MAX_WINDOW_SECONDS",
    "STREAM_READ_SCHEMA_VERSION",
    "STREAM_READ_STALE_SECONDS",
    "STREAM_SUMMARY_BOOK_IMBALANCE",
    "STREAM_SUMMARY_CHANGE_PCT",
    "STREAM_SUMMARY_MAX_CHARS",
    "STREAM_SUMMARY_MAX_SYMBOLS",
    "STREAM_SUMMARY_STALE_SECONDS",
    "STREAM_SUMMARY_WINDOW_SECONDS",
    "STREAM_VIEW_VERSION",
    "RingEntry",
    "StreamFeatureProvider",
    "StreamSummaryConfig",
    "build_stream_code_view",
    "build_stream_market_view",
    "build_stream_summary",
    "choose_sample_seconds",
    "normalize_codes",
    "normalize_stream_code",
    "summary_payload_for_item",
]
