"""盘中市场温度、情绪与微观结构特征的纯函数规则（item 633）。

本模块只做数值计算：没有 I/O、数据库或框架依赖，固定样例即可复算每个数值。
每个特征都写明了公式、样本窗与缺口口径：缺样本返回 ``None`` 并往 ``gaps`` 写原因码，
**不补 0、不猜**。规则化的市场阶段标签（冰点/修复/发酵/分歧/高潮/退潮）只作描述与检索，
不是交易指令，也不会触发下单。

口径速记（与仓库既有约定一致）：
- 收益率/涨跌幅/偏离/失衡均为 **ratio**（``0.0123`` = +1.23%），不是百分数；
- ``spread_bps`` 为基点（``(ask-bid)/mid*10000``，与 ``StreamBook.spread_bps`` 同式）；
- 成交量单位股、成交额单位元；``volume`` / ``amount`` 为当日累计值；
- 时间一律用带时区时刻；传入 ``now`` 时严格丢弃 ``ts > now`` 的样本（不使用未来数据）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from datetime import time as clock_time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, overload

from app.marketdata.domain.models import DepthLevel

#: 规则版本：口径/阈值变更时递增，写进每份快照便于回放对照
TEMPERATURE_RULE_VERSION = "mt-1"

#: 个股微观结构窗口（秒）与新鲜度阈值
MICRO_DEFAULT_WINDOW_SECONDS = 180
MICRO_MIN_WINDOW_SECONDS = 30
MICRO_MAX_WINDOW_SECONDS = 900
MICRO_STALE_AFTER_SECONDS = 90.0
MICRO_MAX_POINTS = 40
#: 短窗收益的观察视界（秒）
RET_HORIZONS: tuple[int, ...] = (30, 60)
#: 量能：最近 60s 成交量 vs 前 60s；分时量比用前 5 分钟均量；量增阈值 2.0×
VOLUME_WINDOW_SECONDS = 60
VOLUME_BASE_WINDOW_SECONDS = 360
VOLUME_SURGE_RATIO = Decimal("2.0")
#: 价量背离：|量能变化| 达到 20% 且方向与价格相反
DIVERGENCE_VOLUME_THRESHOLD = Decimal("0.20")
#: 封单变化回看（秒）
SEAL_CHANGE_WINDOW_SECONDS = 60

#: 归一化参考值（与 marketdata.domain.sentiment 的既有尺度对齐）
LADDER_HEIGHT_FULL = Decimal(6)
SEAL_RATIO_FULL = Decimal("0.03")
ZB_RATE_FULL = Decimal("0.50")
PREMIUM_FLOOR = Decimal("-0.03")
PREMIUM_CEIL = Decimal("0.03")
SECTOR_STRENGTH_FULL = Decimal("0.05")

#: 综合温度分项权重（合计 100）。缺失分项不补 0：按可用权重重新归一，覆盖不足 50 时不出分。
COMPONENT_WEIGHTS: dict[str, int] = {
    "zt_dt_balance": 20,
    "ladder_height": 15,
    "promote_rate": 15,
    "premium_avg": 15,
    "break_heat_inverse": 10,
    "seal_strength": 10,
    "sector_strength": 15,
}
COMPONENT_FORMULAS: dict[str, str] = {
    "zt_dt_balance": "zt_count / (zt_count + dt_count) ∈ [0,1]",
    "ladder_height": "min(max_board, 6) / 6",
    "promote_rate": "clamp(promote_rate, 0, 1)（昨日涨停今日再涨停占比）",
    "premium_avg": "clamp((premium_avg + 0.03) / 0.06, 0, 1)（-3%→0，+3%→1）",
    "break_heat_inverse": "1 - clamp(zb_rate / 0.50, 0, 1)（炸板率越高分越低）",
    "seal_strength": "clamp(avg_seal_ratio / 0.03, 0, 1)（封单额/流通市值均值）",
    "sector_strength": "clamp(max_board_change_pct / 0.05, 0, 1)（最强板块涨幅 / +5%）",
}
MIN_COVERAGE_WEIGHT = 0.5
STAGE_THRESHOLDS: dict[str, float] = {
    "bingdian": 20.0,
    "tuichao": 40.0,
    "xiufu": 62.0,
    "fenghao": 78.0,
    "fenqi_zb_rate_mid": 0.28,
    "fenqi_zt_count_mid": 25,
    "fenqi_zb_rate_high": 0.35,
}

#: gap 原因码（统一字面量，别造同义词）
GAP_NO_SAMPLES = "microstructure.no_samples"
GAP_INSUFFICIENT_SAMPLES = "microstructure.insufficient_samples"
GAP_SHORT_WINDOW_30S = "microstructure.short_window_30s"
GAP_SHORT_WINDOW_60S = "microstructure.short_window_60s"
GAP_VOLUME_BASE_MISSING = "microstructure.volume_base_missing"
GAP_VOLUME_PREV_MISSING = "microstructure.volume_prev_missing"
GAP_VOLUME_PREV_ZERO = "microstructure.volume_prev_zero"
GAP_VOLUME_5M_BASE_MISSING = "microstructure.volume_5m_base_missing"
GAP_VWAP_UNAVAILABLE = "microstructure.vwap_unavailable"
GAP_BOOK_UNAVAILABLE = "microstructure.book_unavailable"
GAP_BOOK_STALE = "microstructure.book_stale"
GAP_SEAL_BASELINE_MISSING = "microstructure.seal_baseline_missing"
GAP_SEAL_BASELINE_ZERO = "microstructure.seal_baseline_zero"
GAP_LIMIT_PRICE_UNAVAILABLE = "microstructure.limit_price_unavailable"
GAP_LARGE_ORDER_UNAVAILABLE = "microstructure.large_order_unavailable"
GAP_FLOW_MISSING = "sector_linkage.flow_missing"
GAP_SNAPSHOT_MISSING = "sector_linkage.snapshot_missing"
GAP_SECTOR_STALE = "sector_linkage.stale"

_CN_TZ = timezone(timedelta(hours=8))
_Q4 = Decimal("0.0001")


@dataclass(frozen=True, slots=True)
class TempTick:
    """单拍行情（与来源无关的领域输入）：``ts`` 为行情时点（as_of）。"""

    ts: datetime
    price: Decimal
    change_pct: Decimal | None
    volume: int
    amount: Decimal
    limit_up: Decimal | None = None


@dataclass(frozen=True, slots=True)
class TempBook:
    """单拍五档（与来源无关的领域输入）：``ts`` 为盘口时点。"""

    ts: datetime
    bids: tuple[DepthLevel, ...] = ()
    asks: tuple[DepthLevel, ...] = ()


def _aware(value: datetime) -> datetime:
    """无时区时刻按 Asia/Shanghai 补齐；带时区原样返回。"""
    return value if value.tzinfo is not None else value.replace(tzinfo=_CN_TZ)


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _f(value: Decimal | float | None, places: int = 4) -> float | None:
    if value is None:
        return None
    return round(float(value), places)


def _clamp01(value: Decimal) -> Decimal:
    if value < 0:
        return Decimal(0)
    if value > 1:
        return Decimal(1)
    return value


def _ret(base: Decimal | None, price: Decimal | None) -> Decimal | None:
    if base is None or price is None or base <= 0 or price <= 0:
        return None
    return ((price / base) - 1).quantize(_Q4, rounding=ROUND_HALF_UP)


def _valid_levels(levels: Sequence[DepthLevel]) -> tuple[DepthLevel, ...]:
    """从第一档起保留连续有效档（价>0 且量>0），缺档即截断，不补零。"""
    out: list[DepthLevel] = []
    for level in levels:
        if level.price is None or level.price <= 0 or level.qty is None or level.qty <= 0:
            break
        out.append(level)
    return tuple(out)


def _point_at(ticks: Sequence[TempTick], target: datetime) -> TempTick | None:
    """不晚于 ``target`` 的最近一笔（as-of 语义，不使用未来样本）。"""
    for tick in reversed(ticks):
        if _aware(tick.ts) <= target:
            return tick
    return None


def _book_at(books: Sequence[TempBook], target: datetime) -> TempBook | None:
    for book in reversed(books):
        if _aware(book.ts) <= target:
            return book
    return None


def _sample_points(ticks: Sequence[TempTick], max_points: int) -> list[dict[str, Any]]:
    if max_points <= 0 or not ticks:
        return []
    if len(ticks) <= max_points:
        chosen = list(ticks)
    else:
        step = (len(ticks) - 1) / (max_points - 1)
        indexes = sorted({round(i * step) for i in range(max_points)})
        chosen = [ticks[index] for index in indexes]
    return [
        {
            "ts": tick.ts,
            "price": _f(tick.price, 4),
            "change_pct": _f(tick.change_pct, 4),
            "volume": int(tick.volume),
            "amount": _f(tick.amount, 2),
        }
        for tick in chosen
    ]


def compute_microstructure(
    *,
    ticks: Sequence[TempTick],
    books: Sequence[TempBook] = (),
    window_seconds: int = MICRO_DEFAULT_WINDOW_SECONDS,
    now: datetime | None = None,
    stale_after_seconds: float = MICRO_STALE_AFTER_SECONDS,
    max_points: int = MICRO_MAX_POINTS,
) -> dict[str, Any]:
    """单票窗口微观结构特征（VWAP 偏离 / 量比 / 五档失衡 / 价量背离 / 封单变化）。

    样本窗 = ``[last_ts - window_seconds, last_ts]``（相对最后一笔数据，避免"最新一笔
    已陈旧"时把整窗丢空）；传入 ``now`` 时 ``ts > now`` 的 tick/五档一律剔除，保证
    回放/测试不会看到未来数据。
    """
    gaps: list[str] = []
    now_ref = _aware(now) if now is not None else None
    ordered_ticks = [
        tick
        for tick in sorted(ticks, key=lambda item: _aware(item.ts))
        if tick.price is not None
        and tick.price > 0
        and (now_ref is None or _aware(tick.ts) <= now_ref)
    ]
    if not ordered_ticks:
        return {
            "available": False,
            "samples": 0,
            "window_seconds": window_seconds,
            "gaps": [GAP_NO_SAMPLES],
        }
    last_ts = _aware(ordered_ticks[-1].ts)
    window_start = last_ts - timedelta(seconds=window_seconds)
    ticks_window = [tick for tick in ordered_ticks if _aware(tick.ts) >= window_start]
    if not ticks_window:
        ticks_window = [ordered_ticks[-1]]

    last = ticks_window[-1]
    first = ticks_window[0]
    if len(ticks_window) < 2:
        gaps.append(GAP_INSUFFICIENT_SAMPLES)

    ret_window = _ret(first.price, last.price) if len(ticks_window) >= 2 else None
    rets: dict[int, Decimal | None] = {}
    for horizon in RET_HORIZONS:
        target = last_ts - timedelta(seconds=horizon)
        base = _point_at(ticks_window, target)
        value = _ret(base.price, last.price) if base is not None else None
        rets[horizon] = value
        if value is None:
            gaps.append(GAP_SHORT_WINDOW_30S if horizon == 30 else GAP_SHORT_WINDOW_60S)

    # 分时均价（当日累计成交额 / 累计成交量）与偏离
    vwap: Decimal | None = None
    vwap_deviation: Decimal | None = None
    if last.volume and last.volume > 0 and last.amount and last.amount > 0:
        vwap = (last.amount / Decimal(last.volume)).quantize(_Q4, rounding=ROUND_HALF_UP)
        vwap_deviation = _ret(vwap, last.price)
    if vwap is None or vwap_deviation is None:
        gaps.append(GAP_VWAP_UNAVAILABLE)

    # 量能：最近 60s vs 前 60s；分时量比：最近 60s vs 前 5 分钟均量。
    # 量能基线允许回看至 5 分钟（`window_seconds` 默认 180 < 360，否则 5 分钟量比永远缺基线）。
    volume_start = last_ts - timedelta(seconds=max(int(window_seconds), VOLUME_BASE_WINDOW_SECONDS))
    volume_ticks = [tick for tick in ordered_ticks if _aware(tick.ts) >= volume_start]
    t60 = last_ts - timedelta(seconds=VOLUME_WINDOW_SECONDS)
    base60 = _point_at(volume_ticks, t60)
    volume_last_60s: int | None = None
    amount_last_60s: Decimal | None = None
    if base60 is not None and last.volume >= base60.volume:
        volume_last_60s = int(last.volume - base60.volume)
        if last.amount >= base60.amount:
            amount_last_60s = last.amount - base60.amount
    else:
        gaps.append(GAP_VOLUME_BASE_MISSING)

    t120 = last_ts - timedelta(seconds=VOLUME_WINDOW_SECONDS * 2)
    base120 = _point_at(volume_ticks, t120)
    volume_prev_60s: int | None = None
    volume_ratio_60s: Decimal | None = None
    if base60 is not None and base120 is not None and base60.volume >= base120.volume:
        volume_prev_60s = int(base60.volume - base120.volume)
        if volume_prev_60s > 0 and volume_last_60s is not None:
            volume_ratio_60s = (Decimal(volume_last_60s) / Decimal(volume_prev_60s)).quantize(
                _Q4, rounding=ROUND_HALF_UP
            )
        elif volume_prev_60s == 0 and volume_last_60s is not None:
            gaps.append(GAP_VOLUME_PREV_ZERO)
    elif volume_last_60s is not None:
        gaps.append(GAP_VOLUME_PREV_MISSING)
    volume_change_60s = (
        (volume_ratio_60s - 1).quantize(_Q4, rounding=ROUND_HALF_UP)
        if volume_ratio_60s is not None
        else None
    )
    volume_surge = bool(volume_ratio_60s is not None and volume_ratio_60s >= VOLUME_SURGE_RATIO)

    volume_ratio_5m: Decimal | None = None
    t360 = last_ts - timedelta(seconds=VOLUME_BASE_WINDOW_SECONDS)
    base360 = _point_at(volume_ticks, t360)
    if base60 is not None and base360 is not None and base60.volume >= base360.volume:
        prev_5m = int(base60.volume - base360.volume)
        if prev_5m > 0 and volume_last_60s is not None:
            volume_ratio_5m = (Decimal(volume_last_60s) / (Decimal(prev_5m) / Decimal(5))).quantize(
                _Q4, rounding=ROUND_HALF_UP
            )
    if volume_ratio_5m is None:
        gaps.append(GAP_VOLUME_5M_BASE_MISSING)

    # 窗口高低与回撤
    high = max(tick.price for tick in ticks_window)
    low = min(tick.price for tick in ticks_window)
    pullback_from_high = _ret(high, last.price)

    # 价量背离（60s）
    price_volume: dict[str, Any] | None = None
    ret_60 = rets.get(60)
    if ret_60 is not None and volume_change_60s is not None:
        if ret_60 > 0 and volume_change_60s < 0:
            state = "价涨量缩"
        elif ret_60 < 0 and volume_change_60s > 0:
            state = "价跌量增"
        elif ret_60 > 0 and volume_change_60s > 0:
            state = "价涨量增"
        elif ret_60 < 0 and volume_change_60s < 0:
            state = "价跌量缩"
        else:
            state = "量价平稳"
        divergent = (ret_60 > 0 and volume_change_60s <= -DIVERGENCE_VOLUME_THRESHOLD) or (
            ret_60 < 0 and volume_change_60s >= DIVERGENCE_VOLUME_THRESHOLD
        )
        price_volume = {
            "state": state,
            "divergent": bool(divergent),
            "ret_60s": _f(ret_60),
            "volume_change_60s": _f(volume_change_60s),
            "threshold": _f(DIVERGENCE_VOLUME_THRESHOLD),
        }

    # 五档（只取 ts <= last_ts 且在窗口内、不晚于 now 的最近一盘）
    clean_books = [
        book
        for book in sorted(books, key=lambda item: _aware(item.ts))
        if _aware(book.ts) <= last_ts
        and (now_ref is None or _aware(book.ts) <= now_ref)
        and _aware(book.ts) >= window_start
    ]
    book_out: dict[str, Any] = {"available": False}
    latest_book: TempBook | None = clean_books[-1] if clean_books else None
    bids: tuple[DepthLevel, ...] = ()
    asks: tuple[DepthLevel, ...] = ()
    if latest_book is not None:
        bids = _valid_levels(latest_book.bids)
        asks = _valid_levels(latest_book.asks)
        best_bid = bids[0].price if bids else None
        best_ask = asks[0].price if asks else None
        spread_bps: Decimal | None = None
        if best_bid is not None and best_ask is not None and best_bid > 0 and best_ask >= best_bid:
            mid = (best_bid + best_ask) / Decimal(2)
            spread_bps = ((best_ask - best_bid) / mid * Decimal(10000)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        imbalance_top1: Decimal | None = None
        if bids and asks:
            denom = bids[0].qty + asks[0].qty
            if denom > 0:
                imbalance_top1 = (Decimal(bids[0].qty - asks[0].qty) / Decimal(denom)).quantize(
                    _Q4, rounding=ROUND_HALF_UP
                )
        bid_volume = sum(level.qty for level in bids)
        ask_volume = sum(level.qty for level in asks)
        total_volume = bid_volume + ask_volume
        imbalance_top5 = (
            (Decimal(bid_volume - ask_volume) / Decimal(total_volume)).quantize(
                _Q4, rounding=ROUND_HALF_UP
            )
            if total_volume > 0
            else None
        )
        book_age_seconds = (
            round((now_ref - _aware(latest_book.ts)).total_seconds(), 1) if now_ref else None
        )
        book_stale = bool(book_age_seconds is not None and book_age_seconds > stale_after_seconds)
        if book_stale:
            gaps.append(GAP_BOOK_STALE)
        book_out = {
            "available": True,
            "ts": latest_book.ts,
            "age_seconds": book_age_seconds,
            "stale": book_stale,
            "best_bid": _f(best_bid, 4),
            "best_ask": _f(best_ask, 4),
            "spread_bps": _f(spread_bps, 2),
            "imbalance_top1": _f(imbalance_top1),
            "imbalance_top5": _f(imbalance_top5),
            "bid_volume": int(bid_volume),
            "ask_volume": int(ask_volume),
            "bid_levels": len(bids),
            "ask_levels": len(asks),
        }
    else:
        gaps.append(GAP_BOOK_UNAVAILABLE)

    # 封单变化（仅涨停价上；需要 60s 前的一档盘口作基线）
    at_limit_up: bool | None = None
    seal: dict[str, Any] | None = None
    if last.limit_up is None or last.limit_up <= 0:
        gaps.append(GAP_LIMIT_PRICE_UNAVAILABLE)
    else:
        at_limit_up = last.price >= last.limit_up
        if at_limit_up:
            if latest_book is None:
                gaps.append(GAP_BOOK_UNAVAILABLE)
            else:
                seal_volume = int(bids[0].qty) if bids else 0
                seal_amount = bids[0].price * Decimal(seal_volume) if bids else Decimal(0)
                baseline = _book_at(
                    clean_books[:-1], last_ts - timedelta(seconds=SEAL_CHANGE_WINDOW_SECONDS)
                )
                prev_bids = _valid_levels(baseline.bids) if baseline is not None else ()
                prev_volume = int(prev_bids[0].qty) if prev_bids else 0
                seal_change: Decimal | None = None
                broken = False
                if baseline is None:
                    gaps.append(GAP_SEAL_BASELINE_MISSING)
                elif prev_volume > 0:
                    seal_change = (Decimal(seal_volume) / Decimal(prev_volume) - 1).quantize(
                        _Q4, rounding=ROUND_HALF_UP
                    )
                    broken = seal_volume == 0
                    if broken:
                        seal_change = Decimal("-1.0000")
                else:
                    gaps.append(GAP_SEAL_BASELINE_ZERO)
                seal = {
                    "at_limit_up": True,
                    "limit_up": _f(last.limit_up, 4),
                    "seal_volume": seal_volume,
                    "seal_amount": _f(seal_amount, 2),
                    "seal_change_60s": _f(seal_change),
                    "broken": broken,
                }

    data_age_seconds: float | None = None
    stale: bool | None = None
    if now_ref is not None:
        data_age_seconds = round((now_ref - last_ts).total_seconds(), 1)
        stale = data_age_seconds > stale_after_seconds
    gaps.append(GAP_LARGE_ORDER_UNAVAILABLE)

    return {
        "available": True,
        "window_seconds": int(window_seconds),
        "samples": len(ticks_window),
        "first_ts": first.ts,
        "last_ts": last.ts,
        "data_age_seconds": data_age_seconds,
        "stale": stale,
        "price": _f(last.price, 4),
        "change_pct": _f(last.change_pct, 4),
        "ret_window": _f(ret_window),
        "ret_30s": _f(rets.get(30)),
        "ret_60s": _f(ret_60),
        "high": _f(high, 4),
        "low": _f(low, 4),
        "pullback_from_high": _f(pullback_from_high),
        "vwap": _f(vwap, 4),
        "vwap_deviation": _f(vwap_deviation),
        "volume_last_60s": volume_last_60s,
        "volume_prev_60s": volume_prev_60s,
        "volume_ratio_60s": _f(volume_ratio_60s),
        "volume_change_60s": _f(volume_change_60s),
        "volume_surge": volume_surge,
        "volume_ratio_5m": _f(volume_ratio_5m),
        "amount_last_60s": _f(amount_last_60s, 2),
        "price_volume": price_volume,
        "book": book_out,
        "at_limit_up": at_limit_up,
        "seal": seal,
        "large_order": None,
        "points": _sample_points(ticks_window, max_points=max_points),
        "gaps": gaps,
    }


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@overload
def _clamp01_float(value: float) -> float: ...


@overload
def _clamp01_float(value: None) -> None: ...


def _clamp01_float(value: float | None) -> float | None:
    if value is None:
        return None
    return max(0.0, min(1.0, value))


def build_market_temperature(
    *,
    money_effect: Mapping[str, Any] | None,
    seal_quality: Mapping[str, Any] | None,
    sector_linkage: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """按透明权重把赚钱效应/封板质量/板块联动折成一个 0–100 温度分 + 阶段标签。

    缺失分项不补 0：只按可用分项的权重重新归一；可用权重覆盖 < 50% 时不出分
    （``available=False``、``stage="unknown"``）。阈值见 ``COMPONENT_FORMULAS`` 与
    ``STAGE_THRESHOLDS``，全部是描述性规则，不是交易信号。
    """
    me = money_effect if money_effect and money_effect.get("available") else None
    sq = seal_quality if seal_quality and seal_quality.get("available") else None
    sl = sector_linkage if sector_linkage and sector_linkage.get("available") else None

    raw: dict[str, float | None] = {key: None for key in COMPONENT_WEIGHTS}
    if me is not None:
        zt = _num(me.get("zt_count"))
        dt = _num(me.get("dt_count"))
        if zt is not None and dt is not None and zt + dt > 0:
            raw["zt_dt_balance"] = zt / (zt + dt)
        max_board = _num(me.get("max_board"))
        if max_board is not None:
            raw["ladder_height"] = max(0.0, min(max_board, float(LADDER_HEIGHT_FULL))) / float(
                LADDER_HEIGHT_FULL
            )
        raw["promote_rate"] = _clamp01_float(_num(me.get("promote_rate")))
        premium = _num(me.get("premium_avg"))
        if premium is not None:
            raw["premium_avg"] = _clamp01_float(
                (premium - float(PREMIUM_FLOOR)) / (float(PREMIUM_CEIL) - float(PREMIUM_FLOOR))
            )
        zb_rate = _num(me.get("zb_rate"))
        if zb_rate is not None:
            raw["break_heat_inverse"] = 1.0 - _clamp01_float(zb_rate / float(ZB_RATE_FULL))
    if sq is not None:
        seal_ratio = _num(sq.get("seal_ratio_avg"))
        if seal_ratio is not None:
            raw["seal_strength"] = _clamp01_float(seal_ratio / float(SEAL_RATIO_FULL))
    if sl is not None:
        strongest = _num(sl.get("max_change_pct"))
        if strongest is not None:
            raw["sector_strength"] = _clamp01_float(strongest / float(SECTOR_STRENGTH_FULL))

    components: dict[str, dict[str, Any]] = {}
    available_weight = 0
    weighted_sum = 0.0
    missing: list[str] = []
    for key, weight in COMPONENT_WEIGHTS.items():
        value = raw[key]
        normalized = None if value is None else round(max(0.0, min(1.0, value)), 4)
        contribution = None
        if normalized is not None:
            available_weight += weight
            contribution = round(weight * normalized, 2)
            weighted_sum += weight * normalized
        else:
            missing.append(key)
        components[key] = {
            "value": None if value is None else round(value, 4),
            "normalized": normalized,
            "weight": weight,
            "contribution": contribution,
            "formula": COMPONENT_FORMULAS[key],
        }

    coverage = available_weight / float(sum(COMPONENT_WEIGHTS.values()))
    zb_rate_value = _num(me.get("zb_rate")) if me is not None else None
    zt_count_value = _num(me.get("zt_count")) if me is not None else None
    zt_count_int = int(zt_count_value) if zt_count_value is not None else 0
    if coverage < MIN_COVERAGE_WEIGHT or available_weight <= 0:
        score: float | None = None
        stage = "unknown"
        stage_reason = f"可用权重覆盖 {coverage:.0%} < {MIN_COVERAGE_WEIGHT:.0%}，不出温度分"
    else:
        score = round(100.0 * weighted_sum / available_weight, 1)
        stage, stage_reason = classify_stage(
            score=score, coverage=coverage, zb_rate=zb_rate_value, zt_count=zt_count_int
        )
    return {
        "available": score is not None,
        "rule_version": TEMPERATURE_RULE_VERSION,
        "score": score,
        "score_range": [0.0, 100.0],
        "stage": stage,
        "stage_reason": stage_reason,
        "display_only": True,
        "coverage": round(coverage, 4),
        "available_weight": available_weight,
        "missing_components": missing,
        "weights": dict(COMPONENT_WEIGHTS),
        "components": components,
    }


def classify_stage(
    *, score: float | None, coverage: float, zb_rate: float | None, zt_count: int
) -> tuple[str, str]:
    """规则化市场阶段标签（只描述、不约束）：分档 + 炸板率修正。"""
    if score is None or coverage < MIN_COVERAGE_WEIGHT:
        return "unknown", f"可用权重覆盖 {coverage:.0%} 不足，不出阶段"
    if score < STAGE_THRESHOLDS["bingdian"]:
        return "冰点", f"score {score} < {STAGE_THRESHOLDS['bingdian']:g}"
    if score < STAGE_THRESHOLDS["tuichao"]:
        return (
            "退潮",
            f"{STAGE_THRESHOLDS['bingdian']:g} <= score {score} < {STAGE_THRESHOLDS['tuichao']:g}",
        )
    if score < STAGE_THRESHOLDS["xiufu"]:
        mid = STAGE_THRESHOLDS["fenqi_zb_rate_mid"]
        if (
            zb_rate is not None
            and zb_rate >= mid
            and zt_count >= int(STAGE_THRESHOLDS["fenqi_zt_count_mid"])
        ):
            return (
                "分歧",
                f"score {score} ∈ [{STAGE_THRESHOLDS['tuichao']:g},{STAGE_THRESHOLDS['xiufu']:g}) 且炸板率 {zb_rate:.1%} ≥ {mid:.0%}",
            )
        return (
            "修复",
            f"score {score} ∈ [{STAGE_THRESHOLDS['tuichao']:g},{STAGE_THRESHOLDS['xiufu']:g})",
        )
    if score < STAGE_THRESHOLDS["fenghao"]:
        high = STAGE_THRESHOLDS["fenqi_zb_rate_high"]
        if zb_rate is not None and zb_rate >= high:
            return (
                "分歧",
                f"score {score} ∈ [{STAGE_THRESHOLDS['xiufu']:g},{STAGE_THRESHOLDS['fenghao']:g}) 且炸板率 {zb_rate:.1%} ≥ {high:.0%}",
            )
        return (
            "发酵",
            f"score {score} ∈ [{STAGE_THRESHOLDS['xiufu']:g},{STAGE_THRESHOLDS['fenghao']:g})",
        )
    return "高潮", f"score {score} >= {STAGE_THRESHOLDS['fenghao']:g}"


def build_sector_linkage(
    *,
    boards: Sequence[Mapping[str, Any]],
    kind: str,
    trade_date: str | date | None,
    stale: bool | None = None,
    data_source: str | None = None,
    source: str | None = None,
    captured_at: datetime | None = None,
    flow_missing_count: int = 0,
    coverage: Mapping[str, Any] | None = None,
    top_n: int = 5,
) -> dict[str, Any]:
    """板块联动概览（强度/扩散/龙头方向）的纯函数聚合，输入为板块榜行。"""
    rows = list(boards)
    gaps: list[str] = []
    if flow_missing_count:
        gaps.append(GAP_FLOW_MISSING)
    if coverage and coverage.get("missing"):
        gaps.append(GAP_SNAPSHOT_MISSING)
    if stale:
        gaps.append(GAP_SECTOR_STALE)

    def _row(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "board_code": row.get("board_code"),
            "board_name": row.get("board_name"),
            "change_pct": _num(row.get("change_pct")),
            "zt_count": row.get("zt_count"),
            "share": _num(row.get("share")),
            "crowd": _num(row.get("crowd")),
            "rank": row.get("rank"),
            "up_count": row.get("up_count"),
            "down_count": row.get("down_count"),
            "main_net": _num(row.get("main_net")),
        }

    quoted = [row for row in rows if row.get("share") is not None]
    with_change = [row for row in rows if _num(row.get("change_pct")) is not None]
    with_limit = [row for row in rows if (_num(row.get("zt_count")) or 0) >= 1]
    strongest = sorted(
        with_change,
        key=lambda row: (_num(row.get("change_pct")) or 0.0, _num(row.get("zt_count")) or 0),
        reverse=True,
    )[:top_n]
    hottest = sorted(
        with_limit,
        key=lambda row: (
            _num(row.get("zt_count")) or 0,
            _num(row.get("change_pct")) or 0.0,
            _num(row.get("share")) or 0.0,
        ),
        reverse=True,
    )[:top_n]
    main_nets = [_num(row.get("main_net")) for row in rows]
    valid_nets = [value for value in main_nets if value is not None]
    up_total = sum(int(row.get("up_count") or 0) for row in rows)
    down_total = sum(int(row.get("down_count") or 0) for row in rows)
    up_ratio = (up_total / (up_total + down_total)) if (up_total + down_total) > 0 else None
    positive_ratio = (
        sum(1 for value in valid_nets if value > 0) / len(valid_nets) if valid_nets else None
    )
    diffusion = (len(with_limit) / len(quoted)) if quoted else None
    max_change = _num(strongest[0].get("change_pct")) if strongest else None
    return {
        "available": bool(rows),
        "kind": kind,
        "trade_date": trade_date.isoformat() if isinstance(trade_date, date) else trade_date,
        "stale": stale,
        "data_source": data_source,
        "source": source,
        "captured_at": captured_at,
        "board_count": len(rows),
        "quoted_count": len(quoted),
        "zt_board_count": len(with_limit),
        "diffusion_ratio": _f(diffusion),
        "up_ratio": _f(up_ratio),
        "main_net_positive_ratio": _f(positive_ratio),
        "max_change_pct": max_change,
        "strongest": [_row(row) for row in strongest],
        "hottest": [_row(row) for row in hottest],
        "gaps": gaps,
    }


def median_clock(values: Sequence[Any]) -> str | None:
    """把时间文本（HH:MM[:SS] / ISO 时刻）取秒数中位数并格式化成 HH:MM；空返回 None。"""
    seconds: list[int] = []
    for value in values:
        if value is None or value == "":
            continue
        text = str(value)
        try:
            if "T" in text or " " in text:
                moment = datetime.fromisoformat(text)
                seconds.append(moment.hour * 3600 + moment.minute * 60 + moment.second)
            else:
                parsed = clock_time.fromisoformat(text)
                seconds.append(parsed.hour * 3600 + parsed.minute * 60 + parsed.second)
        except ValueError:
            continue
    if not seconds:
        return None
    seconds.sort()
    middle = len(seconds) // 2
    if len(seconds) % 2:
        median = seconds[middle]
    else:
        median = (seconds[middle - 1] + seconds[middle]) // 2
    return f"{median // 3600:02d}:{(median % 3600) // 60:02d}"


def _pct(value: Any, *, digits: int = 1) -> str:
    number = _num(value)
    return "—" if number is None else f"{number * 100:.{digits}f}%"


def _signed_pct(value: Any, *, digits: int = 2) -> str:
    number = _num(value)
    return "—" if number is None else f"{number * 100:+.{digits}f}%"


def _amount_text(value: Any) -> str:
    number = _num(value)
    if number is None:
        return "—"
    if abs(number) >= 1e12:
        return f"{number / 1e12:.2f}万亿"
    if abs(number) >= 1e8:
        return f"{number / 1e8:.1f}亿"
    if abs(number) >= 1e4:
        return f"{number / 1e4:.1f}万"
    return f"{number:.0f}"


def _trim(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 1)] + "…"


def render_market_summary(payload: Mapping[str, Any], *, max_chars: int = 800) -> str:
    """把市场温度快照压成一段 ≤ ``max_chars`` 的中文摘要（给唤醒摘要/M2 直接复用）。"""
    temp = payload.get("temperature") or {}
    me = payload.get("money_effect") or {}
    sq = payload.get("seal_quality") or {}
    sl = payload.get("sector_linkage") or {}
    tv = payload.get("turnover") or {}
    lines: list[str] = []
    score = temp.get("score")
    head = (
        f"温度 {score if score is not None else '—'}/100 {temp.get('stage') or 'unknown'}"
        f"（{payload.get('trade_date') or '—'}）"
    )
    lines.append(head)
    if me.get("available"):
        lines.append(
            "赚钱效应：涨停 {zt} / 炸板 {zb}（炸板率 {zbr}）/ 跌停 {dt}；最高 {mb} 板；"
            "晋级率 {pr}；昨日涨停溢价 {pm}".format(
                zt=me.get("zt_count"),
                zb=me.get("zb_count"),
                zbr=_pct(me.get("zb_rate")),
                dt=me.get("dt_count"),
                mb=me.get("max_board"),
                pr=_pct(me.get("promote_rate")),
                pm=_signed_pct(me.get("premium_avg")),
            )
        )
    else:
        lines.append("赚钱效应：不可用（" + str(me.get("reason") or "无三池数据") + "）")
    if sq.get("available"):
        snapshot = sq.get("snapshot") or {}
        lines.append(
            "封板：均封单/流通 {sr}；均封单/成交 {sa}；开板 {opened}/{total}；首封中位 {fs}；"
            "快照 {slot}".format(
                sr=_pct(sq.get("seal_ratio_avg")),
                sa=_pct(sq.get("seal_to_amount_avg")),
                opened=sq.get("opened_count"),
                total=sq.get("sample_count"),
                fs=sq.get("first_seal_median") or "—",
                slot=snapshot.get("slot") or "未采到",
            )
        )
    else:
        lines.append("封板：不可用")
    if sl.get("available"):
        leader = (sl.get("hottest") or [None])[0]
        leader_text = (
            f"{leader.get('board_name')}（{leader.get('zt_count') or 0} 涨停）" if leader else "—"
        )
        lines.append(
            "板块：涨停板块 {ztb}/{quoted}；最强 {name} {chg}；龙头方向 {leader}".format(
                ztb=sl.get("zt_board_count"),
                quoted=sl.get("quoted_count"),
                name=(sl.get("strongest") or [{}])[0].get("board_name")
                if sl.get("strongest")
                else "—",
                chg=_signed_pct((sl.get("strongest") or [{}])[0].get("change_pct"))
                if sl.get("strongest")
                else "—",
                leader=leader_text,
            )
        )
    else:
        lines.append("板块：不可用")
    if tv.get("available"):
        lines.append(
            "成交额：{amt}；较昨日同期 {chg}（{cap}）".format(
                amt=_amount_text(tv.get("amount")),
                chg=_signed_pct(tv.get("amount_change_ratio")),
                cap="拍于 " + str(tv.get("captured_at_text") or tv.get("captured_at") or "—"),
            )
        )
    else:
        lines.append("成交额：不可用")
    gaps = list(payload.get("gaps") or [])
    if gaps:
        lines.append(
            "缺口："
            + "、".join(
                str(gap.get("code") if isinstance(gap, Mapping) else gap) for gap in gaps[:5]
            )
        )
    return _trim("\n".join(lines), max_chars)


def render_stock_summary(payload: Mapping[str, Any], *, max_chars: int = 400) -> str:
    """单票微观结构摘要（≤ ``max_chars``）。"""
    micro = payload.get("microstructure") or {}
    if not micro.get("available"):
        return _trim(f"{payload.get('code')} 微观结构不可用（窗口内无行情样本）", max_chars)
    book = micro.get("book") or {}
    pv = micro.get("price_volume") or {}
    seal = micro.get("seal")
    parts = [
        f"{payload.get('code')} {micro.get('price')}（{_signed_pct(micro.get('change_pct'))}）",
        f"30s {_signed_pct(micro.get('ret_30s'))} 60s {_signed_pct(micro.get('ret_60s'))}",
        f"均价偏离 {_signed_pct(micro.get('vwap_deviation'))}",
        f"量比60s {micro.get('volume_ratio_60s') if micro.get('volume_ratio_60s') is not None else '—'} 5m {micro.get('volume_ratio_5m') if micro.get('volume_ratio_5m') is not None else '—'}",
        f"五档失衡 {book.get('imbalance_top5') if book.get('imbalance_top5') is not None else '—'}",
    ]
    if pv:
        parts.append(f"价量 {pv.get('state')}")
    if seal:
        parts.append(
            f"封单 {_amount_text(seal.get('seal_amount'))} 60s变化 {_signed_pct(seal.get('seal_change_60s'))}"
        )
    if micro.get("stale"):
        parts.append("数据已过期")
    text = "｜".join(parts)
    gaps = micro.get("gaps") or []
    if gaps:
        text += "｜缺口 " + "、".join(gaps[:4])
    return _trim(text, max_chars)


def render_sector_summary(payload: Mapping[str, Any], *, max_chars: int = 400) -> str:
    """板块温度摘要（≤ ``max_chars``）。"""
    sec = payload.get("sector_temperature") or {}
    if not sec.get("available"):
        return _trim(
            f"{payload.get('sector_code')} 板块特征不可用（无本地板块/涨停数据）", max_chars
        )
    strength = sec.get("strength") or {}
    breadth = sec.get("breadth") or {}
    relative = sec.get("relative") or {}
    leader = sec.get("leader")
    zt_text = breadth.get("limit_up_count") if breadth.get("limit_up_count") is not None else "—"
    member_text = breadth.get("member_count") if breadth.get("member_count") is not None else "—"
    rank_text = strength.get("rank") if strength.get("rank") is not None else "—"
    kind_count = sec.get("kind_board_count") if sec.get("kind_board_count") is not None else "—"
    parts = [
        f"{sec.get('sector_name')}（{sec.get('kind')}）{_signed_pct(strength.get('change_pct'))}",
        f"涨停 {zt_text}/成分 {member_text}",
        f"同 kind 名次 {rank_text}/{kind_count}",
        f"主力净额 {_amount_text(strength.get('main_net'))}",
        f"相对同 kind 均值 {_signed_pct(relative.get('vs_kind_mean_change_pct'))}",
    ]
    if leader:
        parts.append(f"龙头 {leader.get('name')}（{leader.get('board_count')}板）")
    if sec.get("stale"):
        parts.append("数据非盘中新鲜")
    text = "｜".join(parts)
    gaps = sec.get("gaps") or []
    if gaps:
        text += "｜缺口 " + "、".join(str(gap) for gap in gaps[:4])
    return _trim(text, max_chars)


def temperature_payload_status(
    *, requested: Sequence[str], available: Mapping[str, bool], stale: bool
) -> tuple[str, list[str]]:
    """统一 ``status`` 判定：全缺→not_available；有缺→partial；陈旧→stale；否则 ok。"""
    unavailable = [name for name in requested if not available.get(name, False)]
    if len(unavailable) == len(requested):
        return "not_available", unavailable
    if unavailable:
        return "partial", unavailable
    if stale:
        return "stale", unavailable
    return "ok", unavailable


#: 个股微观结构分（`strategy-features.v1` 的 `stock_microstructure_score`）的分项权重与口径。
#: 与市场概览温度 `COMPONENT_WEIGHTS` 同思路：缺失分项不补 0，按可用权重重新归一，
#: 覆盖不足 50% 不出分（返回 None，由上层记 Unknown / feature_unknown gap）。
STOCK_SCORE_WEIGHTS: dict[str, int] = {
    "momentum": 30,
    "volume": 20,
    "imbalance": 25,
    "spread": 15,
    "pullback": 10,
}
STOCK_SCORE_MIN_COVERAGE = 0.5
#: 各分项归一分母（线性夹到 0..1）；口径写在 `stock_microstructure_score_from_micro` docstring。
STOCK_MOMENTUM_FULL_RATIO = 0.01  # ±1% 短窗收益
STOCK_VOLUME_FULL_RATIO = 2.0  # 60s 量比 2.0 倍
STOCK_SPREAD_FULL_BPS = 50.0  # 价差 50bps 归零
STOCK_PULLBACK_FULL_RATIO = 0.03  # 距窗口高回撤 3% 归零


def stock_microstructure_score_from_micro(micro: Mapping[str, Any] | None) -> Decimal | None:
    """把 633 `compute_microstructure` 的结果折成一个 0–100 的个股微观结构分。

    透明线性口径（ratio 口径，见模块头）：

    - momentum（30）：优先 `ret_30s`，缺失回退 `ret_60s`；`0.5 + r / (2*1%)`，±1% ↔ 0/1。
    - volume（20）：`volume_ratio_60s / 2.0`（1 倍 → 0.5，2 倍 → 1）。
    - imbalance（25）：`(imbalance_top1 + 1) / 2`（-1..1 ↔ 0..1），仅盘口可用时。
    - spread（15）：`1 - spread_bps / 50`（0bps → 1，50bps → 0）。
    - pullback（10）：`1 + pullback_from_high / 3%`（处于窗口高 → 1，回撤 3% → 0）。

    可用权重合计 < 50% 或输入不可用 → `None`（Unknown，**不补 0**）。
    """
    if not micro or not micro.get("available"):
        return None
    components: dict[str, float] = {}
    ret = micro.get("ret_30s")
    if ret is None:
        ret = micro.get("ret_60s")
    if ret is not None:
        components["momentum"] = _clamp01_float(0.5 + float(ret) / (2.0 * STOCK_MOMENTUM_FULL_RATIO))
    volume_ratio = micro.get("volume_ratio_60s")
    if volume_ratio is not None:
        components["volume"] = _clamp01_float(float(volume_ratio) / STOCK_VOLUME_FULL_RATIO)
    book = micro.get("book") or {}
    if book.get("available"):
        imbalance = book.get("imbalance_top1")
        if imbalance is not None:
            components["imbalance"] = _clamp01_float((float(imbalance) + 1.0) / 2.0)
        spread = book.get("spread_bps")
        if spread is not None:
            components["spread"] = _clamp01_float(1.0 - float(spread) / STOCK_SPREAD_FULL_BPS)
    pullback = micro.get("pullback_from_high")
    if pullback is not None:
        components["pullback"] = _clamp01_float(1.0 + float(pullback) / STOCK_PULLBACK_FULL_RATIO)
    total_weight = sum(STOCK_SCORE_WEIGHTS.values())
    available_weight = sum(STOCK_SCORE_WEIGHTS[key] for key in components)
    if available_weight <= 0 or available_weight < STOCK_SCORE_MIN_COVERAGE * total_weight:
        return None
    weighted = sum(components[key] * STOCK_SCORE_WEIGHTS[key] for key in components)
    score = 100.0 * weighted / available_weight
    return Decimal(str(round(score, 2))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def stock_microstructure_score(
    *,
    ticks: Sequence[TempTick],
    books: Sequence[TempBook] = (),
    window_seconds: int = MICRO_DEFAULT_WINDOW_SECONDS,
    now: datetime | None = None,
    stale_after_seconds: float = MICRO_STALE_AFTER_SECONDS,
) -> Decimal | None:
    """633 个股微观结构分（严格 as-of）：`compute_microstructure` + 透明折分。

    回放与实时共用同一个纯函数：传入的 `ticks`/`books` 必须只含 `ts <= now` 的可见样本
    （`compute_microstructure` 内部同样会丢弃未来样本）。无样本/覆盖不足返回 `None`。
    """
    micro = compute_microstructure(
        ticks=ticks,
        books=books,
        window_seconds=window_seconds,
        now=now,
        stale_after_seconds=stale_after_seconds,
    )
    return stock_microstructure_score_from_micro(micro)
