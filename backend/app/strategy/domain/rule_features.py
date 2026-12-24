"""声明式盘中策略规则的特征目录 `strategy-features.v1`（item 637 S1）。

目录只是**白名单与口径登记**：规则 spec 只能引用这里列出的特征，真实计算在
S2/S3 的 `rule_features` 求值函数里（标签/窗口与 631 `quote_stream_signals`、633
`market_temperature` 同源）。633 概览/板块温度只有实时快照、历史 as-of 未做，因此
这里显式标 `replay=False`：登记特征存在，但不伪造历史取值（回放求值为 Unknown、
门槛报告给 `feature.replay_unavailable` warning）。

纯领域模块：零框架依赖，不读 IO。
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from app.marketdata.domain.market_temperature import (
    MICRO_DEFAULT_WINDOW_SECONDS,
    TempBook,
    TempTick,
    compute_microstructure,
    stock_microstructure_score_from_micro,
)
from app.marketdata.domain.models import DepthLevel

FEATURE_CATALOG_VERSION = "strategy-features.v1"

_RETURN_QUANT = Decimal("0.000001")
_RATIO_QUANT = Decimal("0.0001")
_SPREAD_QUANT = Decimal("0.01")


@dataclass(frozen=True, slots=True)
class FeatureSpec:
    """一个特征的登记项（名字、单位、来源、实时/回放可用性）。"""

    name: str
    unit: str
    source: str
    realtime: bool
    replay: bool
    description: str

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "unit": self.unit,
            "source": self.source,
            "realtime": self.realtime,
            "replay": self.replay,
            "description": self.description,
        }


#: `strategy-features.v1` 全表。名字与 631/633 已有字段/口径对齐（见设计 §4.3）。
_FEATURES: tuple[FeatureSpec, ...] = (
    FeatureSpec("price", "元", "latest tick", True, True, "最新成交价"),
    FeatureSpec("pct_chg", "%", "tick.change_pct", True, True, "当日涨跌幅（百分数）"),
    FeatureSpec("high_day", "元", "tick.high", True, True, "当日最高价"),
    FeatureSpec("low_day", "元", "tick.low", True, True, "当日最低价"),
    FeatureSpec("limit_up", "元", "tick.limit_up", True, True, "涨停价"),
    FeatureSpec("limit_down", "元", "tick.limit_down", True, True, "跌停价"),
    FeatureSpec("ret_30s", "%", "ring.series", True, True, "近 30s 收益率（百分数）"),
    FeatureSpec("ret_60s", "%", "ring.series", True, True, "近 60s 收益率（百分数）"),
    FeatureSpec("ret_180s", "%", "ring.series", True, True, "近 180s 收益率（百分数）"),
    FeatureSpec("volume_delta_60s", "股", "ring.series", True, True, "近 60s 成交量增量"),
    FeatureSpec(
        "volume_surge_ratio", "倍", "ring.series", True, True, "近 60s 均量 / 前 60s 均量"
    ),
    FeatureSpec("book_imbalance", "-1..1", "StreamBook.imbalance", True, True, "买一/卖一盘口失衡"),
    FeatureSpec("spread_bps", "bps", "StreamBook.spread_bps", True, True, "买卖价差（基点）"),
    FeatureSpec("bid1", "元", "StreamBook.bid1", True, True, "买一价（缺失为 Unknown）"),
    FeatureSpec("ask1", "元", "StreamBook.ask1", True, True, "卖一价（缺失为 Unknown）"),
    FeatureSpec(
        "market_temperature_score",
        "分",
        "633 market_temperature（实时概览）",
        True,
        False,
        "市场温度分（633 历史 as-of 未做，回放不可用）",
    ),
    FeatureSpec(
        "stock_microstructure_score",
        "分",
        "633 stock_microstructure（严格 as-of）",
        True,
        True,
        "个股微观结构分",
    ),
    FeatureSpec(
        "sector_temperature_score",
        "分",
        "633 sector_temperature（实时概览）",
        True,
        False,
        "板块温度分（633 历史 as-of 未做，回放不可用）",
    ),
)

FEATURE_CATALOG: dict[str, FeatureSpec] = {item.name: item for item in _FEATURES}

#: 回放不可用的特征（实时可用；登记但不伪造历史值）。
REPLAY_UNAVAILABLE_FEATURES: frozenset[str] = frozenset(
    name for name, spec in FEATURE_CATALOG.items() if not spec.replay
)


def is_known_feature(name: object) -> bool:
    return isinstance(name, str) and name in FEATURE_CATALOG


def feature_names() -> tuple[str, ...]:
    return tuple(FEATURE_CATALOG)


def catalog_payload() -> list[dict[str, object]]:
    return [item.to_dict() for item in _FEATURES]


# --------------------------------------------------------------------------- 求值（S2）


@dataclass(frozen=True, slots=True)
class FeatureFrame:
    """实时 ring 与回放帧的统一求值输入（同构转换后喂给同一 `compute_features`）。

    实时来自 `RingEntry`（tick + book），回放来自 `ReplayFrame`（缺的字段留 None→Unknown）。
    `ts` 是采集/帧时刻，用于窗口切片；`compute_features` 只使用 `ts <= now` 的帧。
    """

    ts: datetime
    price: Decimal | None = None
    volume: int | None = None
    change_pct: Decimal | None = None
    high: Decimal | None = None
    low: Decimal | None = None
    limit_up: Decimal | None = None
    limit_down: Decimal | None = None
    bid1: Decimal | None = None
    ask1: Decimal | None = None
    book_imbalance: Decimal | None = None
    spread_bps: Decimal | None = None
    #: 当日累计成交额（633 微观结构用；缺失保持 None，不伪造 0）。
    amount: Decimal | None = None
    #: 盘口档位 (price, qty)，用于 633 `compute_microstructure` 的盘口指标。
    bids: tuple[tuple[Decimal, int], ...] = ()
    asks: tuple[tuple[Decimal, int], ...] = ()

    @property
    def has_book(self) -> bool:
        return (
            self.bid1 is not None
            or self.ask1 is not None
            or self.book_imbalance is not None
            or self.spread_bps is not None
        )


def _opt_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return parsed if parsed.is_finite() else None


def _imbalance(bid_qty: int, ask_qty: int) -> Decimal | None:
    total = bid_qty + ask_qty
    if total <= 0:
        return None
    return (Decimal(bid_qty - ask_qty) / Decimal(total)).quantize(_RATIO_QUANT)


def _spread_bps(bid: Decimal, ask: Decimal) -> Decimal | None:
    if bid <= 0 or ask <= 0:
        return None
    mid = (bid + ask) / Decimal(2)
    if mid <= 0:
        return None
    return ((ask - bid) / mid * Decimal(10000)).quantize(_SPREAD_QUANT)


def feature_frame_from_book_fields(
    *,
    ts: datetime,
    bid: Decimal | None,
    ask: Decimal | None,
    bid_qty: int | None,
    ask_qty: int | None,
) -> tuple[Decimal | None, Decimal | None, Decimal | None, Decimal | None]:
    """返回 (bid1, ask1, book_imbalance, spread_bps)；缺侧保持 None。"""
    imbalance = (
        _imbalance(bid_qty, ask_qty)
        if bid is not None and ask is not None and bid_qty is not None and ask_qty is not None
        else None
    )
    spread = _spread_bps(bid, ask) if bid is not None and ask is not None else None
    return bid, ask, imbalance, spread


def _levels(raw: Any) -> tuple[tuple[Decimal, int], ...]:
    out: list[tuple[Decimal, int]] = []
    for level in raw or ():
        price = _opt_decimal(getattr(level, "price", None))
        qty = getattr(level, "qty", None)
        if price is None or qty is None:
            continue
        out.append((price, int(qty)))
    return tuple(out)


def feature_frame_from_ring_entry(entry: Any) -> FeatureFrame:
    """实时 `RingEntry` → `FeatureFrame`（只读属性，不依赖 marketdata 模块）。"""
    tick = getattr(entry, "tick", None)
    book = getattr(entry, "book", None)
    bid1 = ask1 = imbalance = spread = None
    bids: tuple[tuple[Decimal, int], ...] = ()
    asks: tuple[tuple[Decimal, int], ...] = ()
    if book is not None:
        best_bid = getattr(book, "best_bid", None)
        best_ask = getattr(book, "best_ask", None)
        bid_price = getattr(best_bid, "price", None) if best_bid is not None else None
        ask_price = getattr(best_ask, "price", None) if best_ask is not None else None
        raw_imb = _opt_decimal(getattr(book, "imbalance", None))
        imbalance = raw_imb.quantize(_RATIO_QUANT) if raw_imb is not None else None
        spread = _opt_decimal(getattr(book, "spread_bps", None))
        bid1, ask1 = bid_price, ask_price
        bids = _levels(getattr(book, "bids", ()))
        asks = _levels(getattr(book, "asks", ()))
    if tick is not None:
        price = _opt_decimal(getattr(tick, "price", None))
        volume = getattr(tick, "volume", None)
        return FeatureFrame(
            ts=entry.ts,
            price=price if price is not None and price > 0 else None,
            volume=int(volume) if volume is not None else None,
            change_pct=_opt_decimal(getattr(tick, "change_pct", None)),
            high=_opt_decimal(getattr(tick, "high", None)),
            low=_opt_decimal(getattr(tick, "low", None)),
            limit_up=_opt_decimal(getattr(tick, "limit_up", None)),
            limit_down=_opt_decimal(getattr(tick, "limit_down", None)),
            bid1=bid1,
            ask1=ask1,
            book_imbalance=imbalance,
            spread_bps=spread,
            amount=_opt_decimal(getattr(tick, "amount", None)),
            bids=bids,
            asks=asks,
        )
    return FeatureFrame(
        ts=entry.ts,
        bid1=bid1,
        ask1=ask1,
        book_imbalance=imbalance,
        spread_bps=spread,
        bids=bids,
        asks=asks,
    )


def feature_frame_from_replay_frame(
    frame: Any,
    *,
    limit_up: Decimal | None = None,
    limit_down: Decimal | None = None,
    high: Decimal | None = None,
    low: Decimal | None = None,
) -> FeatureFrame:
    """回放 `ReplayFrame` → `FeatureFrame`。

    `ReplayFrame` 本身没有日高/日低与成交额：`high`/`low` 由 `RuleReplayStrategy` 按
    **当日已见可见帧**累计传入（as-of，不读未来）；没有就保持 None（Unknown，不伪造）。
    """
    price = _opt_decimal(getattr(frame, "price", None))
    volume = getattr(frame, "volume", None)
    book = getattr(frame, "book", None)
    bid1 = ask1 = imbalance = spread = None
    bids: tuple[tuple[Decimal, int], ...] = ()
    asks: tuple[tuple[Decimal, int], ...] = ()
    if book is not None:
        bids = _levels(getattr(book, "bids", ()))
        asks = _levels(getattr(book, "asks", ()))
        bid = _opt_decimal(getattr(book, "bid1", None))
        ask = _opt_decimal(getattr(book, "ask1", None))
        bid_qty = bids[0][1] if bids else None
        ask_qty = asks[0][1] if asks else None
        bid1, ask1, imbalance, spread = feature_frame_from_book_fields(
            ts=frame.ts,
            bid=bid,
            ask=ask,
            bid_qty=bid_qty,
            ask_qty=ask_qty,
        )
    return FeatureFrame(
        ts=frame.ts,
        price=price if price is not None and price > 0 else None,
        volume=int(volume) if volume is not None else None,
        change_pct=_opt_decimal(getattr(frame, "change_pct", None)),
        high=high,
        low=low,
        limit_up=limit_up,
        limit_down=limit_down,
        bid1=bid1,
        ask1=ask1,
        book_imbalance=imbalance,
        spread_bps=spread,
        bids=bids,
        asks=asks,
    )


def _latest_at_or_before(
    frames: Sequence[FeatureFrame], target: datetime
) -> FeatureFrame | None:
    """`frames` 已按 ts 升序且 price 有效；取 ts <= target 的最后一帧。"""
    if not frames or frames[0].ts > target:
        return None
    index = bisect_right(frames, target, key=lambda fr: fr.ts) - 1
    if index < 0:
        return None
    return frames[index]


def _return_pct(
    priced: Sequence[FeatureFrame], last: FeatureFrame, seconds: int
) -> Decimal | None:
    base = _latest_at_or_before(priced, last.ts - timedelta(seconds=seconds))
    if base is None or base.price is None or base.price <= 0 or last.price is None:
        return None
    return ((last.price - base.price) / base.price * Decimal(100)).quantize(
        _RETURN_QUANT
    )


def _volume_delta(
    priced: Sequence[FeatureFrame], last: FeatureFrame, seconds: int
) -> Decimal | None:
    if last.volume is None:
        return None
    base = _latest_at_or_before(priced, last.ts - timedelta(seconds=seconds))
    if base is None or base.volume is None:
        return None
    delta = last.volume - base.volume
    if delta < 0:
        # 成交量回绕（换日/重置）不伪造负增量——按 Unknown 处理并交由上层记 gap。
        return None
    return Decimal(delta)


def _surge_ratio(priced: Sequence[FeatureFrame], last: FeatureFrame) -> Decimal | None:
    if last.volume is None:
        return None
    at_60 = _latest_at_or_before(priced, last.ts - timedelta(seconds=60))
    at_120 = _latest_at_or_before(priced, last.ts - timedelta(seconds=120))
    if at_60 is None or at_120 is None:
        return None
    if at_60.volume is None or at_120.volume is None:
        return None
    recent = last.volume - at_60.volume
    prior = at_60.volume - at_120.volume
    if recent < 0 or prior <= 0:
        return None
    return (Decimal(recent) / Decimal(prior)).quantize(_RATIO_QUANT)


def _stock_microstructure_score(
    priced: Sequence[FeatureFrame],
    visible: Sequence[FeatureFrame],
    now: datetime,
) -> Decimal | None:
    """633 个股微观结构分（纯领域、严格 as-of）：回放与实时共用同一函数。"""
    if not priced:
        return None
    ticks = [
        TempTick(
            ts=frame.ts,
            price=frame.price if frame.price is not None else Decimal(0),
            change_pct=frame.change_pct,
            volume=int(frame.volume) if frame.volume is not None else 0,
            amount=frame.amount if frame.amount is not None else Decimal(0),
            limit_up=frame.limit_up,
        )
        for frame in priced
    ]
    books = [
        TempBook(
            ts=frame.ts,
            bids=tuple(DepthLevel(price=price, qty=qty) for price, qty in frame.bids),
            asks=tuple(DepthLevel(price=price, qty=qty) for price, qty in frame.asks),
        )
        for frame in visible
        if frame.bids or frame.asks
    ]
    micro = compute_microstructure(
        ticks=ticks,
        books=books,
        window_seconds=MICRO_DEFAULT_WINDOW_SECONDS,
        now=now,
    )
    return stock_microstructure_score_from_micro(micro)


def compute_features(
    code: str,
    now: datetime,
    frames: Sequence[FeatureFrame],
    temperature: Mapping[str, Any] | None = None,
) -> dict[str, Decimal | None]:
    """按 `strategy-features.v1` 计算一只代码在 `now` 的特征（纯函数、不读未来）。

    - 只使用 `frame.ts <= now` 的帧；缺数据/无法计算的特征为 `None`（Unknown，不当 0）。
    - 窗口收益率/量比与 631 `quote_stream_signals` 同口径（% 与倍）。
    - `market_temperature_score` / `sector_temperature_score` 取自 `temperature` 快照
      （633 历史 as-of 未做：回放为 Unknown；实时由 runner 注入的 633 快照提供，缺失即
      Unknown、不补 0）。
    - `stock_microstructure_score`：优先取 `temperature` 快照里的 633 实时值；缺失时
      直接用同一组可见帧调 633 纯函数 `compute_microstructure` + 透明折分（回放与实时
      同一公式，严格 `ts <= now`）。
    """
    del code  # 帧已按代码切好；保留参数与设计签名一致
    visible = sorted(
        (frame for frame in frames if frame.ts <= now), key=lambda f: f.ts
    )
    priced = [f for f in visible if f.price is not None and f.price > 0]
    last = priced[-1] if priced else None
    book_frame = next((f for f in reversed(visible) if f.has_book), None)
    temp = temperature or {}

    features: dict[str, Decimal | None] = {name: None for name in FEATURE_CATALOG}
    if last is not None:
        features["price"] = last.price
        features["pct_chg"] = last.change_pct
        features["high_day"] = last.high
        features["low_day"] = last.low
        features["limit_up"] = last.limit_up
        features["limit_down"] = last.limit_down
        features["ret_30s"] = _return_pct(priced, last, 30)
        features["ret_60s"] = _return_pct(priced, last, 60)
        features["ret_180s"] = _return_pct(priced, last, 180)
        features["volume_delta_60s"] = _volume_delta(priced, last, 60)
        features["volume_surge_ratio"] = _surge_ratio(priced, last)
    if book_frame is not None:
        features["book_imbalance"] = book_frame.book_imbalance
        features["spread_bps"] = book_frame.spread_bps
        features["bid1"] = book_frame.bid1
        features["ask1"] = book_frame.ask1
    features["market_temperature_score"] = _opt_decimal(
        temp.get("market_temperature_score")
    )
    features["sector_temperature_score"] = _opt_decimal(
        temp.get("sector_temperature_score")
    )
    stock_score = _opt_decimal(temp.get("stock_microstructure_score"))
    if stock_score is None:
        stock_score = _stock_microstructure_score(priced, visible, now)
    features["stock_microstructure_score"] = stock_score
    return features


__all__ = [
    "FEATURE_CATALOG",
    "FEATURE_CATALOG_VERSION",
    "REPLAY_UNAVAILABLE_FEATURES",
    "FeatureFrame",
    "FeatureSpec",
    "catalog_payload",
    "compute_features",
    "feature_frame_from_replay_frame",
    "feature_frame_from_ring_entry",
    "feature_names",
    "is_known_feature",
]
