"""盘中实时选股（screen_query `live=true`）的内存覆盖与字段口径。

分工：
- `screen_repository.SqlScreenMarket.load_live_base` 只读 T-1 及之前的日线、
  证券主数据、交易日/板块快照，并把历史 `Bar` 序列挂在 universe 上；
- `screen_query.ScreenQuery` 负责时段闸门、行情快照端口调用与 stale 判定；
- 本模块是纯函数：把东财全市场实时快照（price/open/high/low/volume/amount/
  volume_ratio）覆盖到 T-1 行上，用与盘后物化**同一份** `compute_indicators`
  现算 P1（历史 Bar + 今日合成 Bar），再算截面排名。

口径（docs/design/live-market-screen.md）：
- 箱体/均量窗口都不含扫描日：`box_*_{n}` = T-n..T-1，`vol_mult_{n}` 分母 =
  前 n 个已收盘交易日；`box_days_{n}` 从 T-1 往前的连续箱体天数；
- 今日合成 Bar 的 close/volume 是**当日截至快照时点的累计值**，所以
  `vol_mult_20` 等是「盘中累计量口径」，会随成交继续变大，不是全日终值；
- 不写 `kline_daily` / `fact_indicator_daily` 等日线事实表，只活在本次查询内存；
- 缺少今日 high/low 时 `drawdown_from_high_*` / `amplitude` 为 null；缺少成
  交量时量能类指标为 null；数据不足（次新/停牌/历史栏不足）由同一 min_bars
  规则给 null，绝不补 0；`box_days_*` 无历史时为 0（注册表原语义：没有连续箱体）。
- 资金/估值（除 float_cap/float_share）/涨停池细节/龙虎榜/近60日涨停在实时
  查询里不可用（上游快照没有这些实时字段），查询条件用到时显式报
  `screen.live.unsupported_field`，不拿 T-1 值冒充今日。
"""
from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Final

from app.analysis.domain.indicators import (
    INDICATOR_BY_NAME,
    MATERIALIZED_SPECS,
    Bar,
    compute_cross_ranks,
    compute_indicators,
)
from app.analysis.domain.screen_dsl import Values, override_key
from app.analysis.domain.screen_fields import FIELD_BY_NAME
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import to_cn
from app.shared.kernel.trading_rules import limit_pct

#: 实时快照超过这个年龄（多数标的）视为过期，不拿旧快照冒充当前盘中。
LIVE_QUOTE_MAX_AGE_SECONDS: Final = 180.0

#: 相对涨跌停判定的容差（与 repository 的 _LIMIT_TOL 同口径）。
_LIMIT_TOL: Final = 0.0005

#: 实时快照里没有对应口径的字段：查询条件/排序/展示用到时拒绝或置空。
_LIVE_UNSUPPORTED_NAMES: Final[frozenset[str]] = frozenset(
    {
        # 资金流（需盘中 ulist f62 等字段，不在 live screen snapshot 里）
        "main_net",
        "super_net",
        "big_net",
        "small_net",
        "main_pct",
        "super_pct",
        "big_pct",
        "small_pct",
        # 估值：PE/PB/总市值依赖 T-1 或股本口径，实时查询不混用（float_cap 可现算）
        "pe_ttm",
        "pb",
        "total_cap",
        # 涨停/炸板/跌停池细节：盘中池子不是收盘定格
        "zt_stat",
        "board_count",
        "break_count",
        "first_seal_time",
        "last_seal_time",
        "seal_amount",
        "seal_ratio",
        # 板块拥挤度/水位/涨停家数依赖已收盘的 sector_daily/zt_pool，盘中不新鲜
        "sector_zt_count",
        "sector_crowd",
        "sector_water_30",
    }
)
_LIVE_UNSUPPORTED_SOURCE_KINDS: Final[frozenset[str]] = frozenset()
# 龙虎榜聚合与 limit_up_seal_60d 都是 T-1/已结束交易日口径，盘中可直接沿用
#  装载的历史底座（不是今天的盘中值）。

#: 查询用到即拒绝的实时字段集合（含龙虎榜/近 60 日涨停）。
UNSUPPORTED_LIVE_FIELDS: Final[frozenset[str]] = frozenset(
    name
    for name, spec in FIELD_BY_NAME.items()
    if name in _LIVE_UNSUPPORTED_NAMES or spec.source_kind in _LIVE_UNSUPPORTED_SOURCE_KINDS
)

#: 每次实时选股要把这些字段从 T-1 行里清空，避免旧值被当成今日。
_FIELDS_TO_CLEAR: Final[tuple[str, ...]] = tuple(sorted(UNSUPPORTED_LIVE_FIELDS))


def live_field_supported(name: str) -> bool:
    """该字段是否属于盘中实时可用口径（不在目录里也视为不支持）。"""
    return name in FIELD_BY_NAME and name not in UNSUPPORTED_LIVE_FIELDS


def ensure_live_fields_supported(fields: Iterable[str]) -> None:
    """实时查询条件/排序/分组里出现不支持字段时明确报错（展示 include 置空+标记）。"""
    unsupported = sorted({name for name in fields if not live_field_supported(name)})
    if not unsupported:
        return
    raise InvalidArgument(
        "盘中实时选股不支持这些字段：" + ", ".join(unsupported)
        + "（实时快照只有价量/箱体/排名/板块涨幅口径；资金、估值、涨停池细节等"
        "请去掉 live 查盘后，或改用支持字段；龙虎榜与 limit_up_seal_60d 按 T-1/已结束交易日口径支持）",
        code="screen.live.unsupported_field",
        detail={
            "fields": unsupported,
            "live_supported_hint": "行情价量、materialized P1、cross rank P1、sector_change_pct/sector_main_net/sector_rank、float_cap、lhb_*（T-1 口径）、limit_up_seal_60d（已结束交易日窗口）",
        },
    )


def _opt_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _opt_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _positive_float(value: Any) -> float | None:
    parsed = _opt_float(value)
    return parsed if parsed is not None and parsed > 0 else None


def _change_over(price: float, history: Sequence[Bar], span: int) -> float | None:
    if len(history) < span:
        return None
    base = float(history[-span].close)
    return price / base - 1.0 if base > 0 else None


def quote_as_of(quotes: Sequence[Any]) -> datetime | None:
    """快照里所有标的 as_of 的最大值（带时区，按 CN 解释）。"""
    values = [to_cn(q.as_of) for q in quotes if getattr(q, "as_of", None) is not None]
    return max(values) if values else None


def quotes_stale(
    quotes: Sequence[Any],
    *,
    now: datetime,
    max_age_seconds: float = LIVE_QUOTE_MAX_AGE_SECONDS,
) -> tuple[int, int]:
    """返回 (as_of 数量, 已过期数量)；多数过期由调用方判 stale 并报错。"""
    current = to_cn(now)
    cutoff = current - timedelta(seconds=max_age_seconds)
    as_of_values = [
        to_cn(q.as_of) for q in quotes if getattr(q, "as_of", None) is not None
    ]
    stale = sum(1 for value in as_of_values if value < cutoff)
    return len(as_of_values), stale


@dataclass(frozen=True, slots=True)
class LiveOverlayResult:
    """一次实时覆盖的结果（只活在内存，不落库）。"""

    rows: list[Values]
    data_version: str
    gaps: tuple[str, ...]
    coverage: dict[str, Any]
    quote_as_of: datetime


def apply_live_overlay(
    rows: Sequence[Values],
    history_bars: Mapping[str, Sequence[Bar]],
    *,
    live_day: date,
    prev_trade_date: date,
    now: datetime,
    quotes: Sequence[Any],
    empty_codes: Sequence[str] = (),
    failed_batches: int = 0,
    box_days_caps: Mapping[str, float] | None = None,
    quote_max_age_seconds: float = LIVE_QUOTE_MAX_AGE_SECONDS,
) -> LiveOverlayResult:
    """把实时快照覆盖到 T-1 行上并现算 P1（纯内存，不触库）。"""
    moment = to_cn(now)
    stale_cutoff = moment - timedelta(seconds=float(quote_max_age_seconds))
    quote_by_code = {
        str(getattr(q, "code", "")): q
        for q in quotes
        if str(getattr(q, "code", "") or "").strip()
    }
    empty_set = {str(code) for code in empty_codes}
    requested = len(rows)
    quote_count = sum(1 for row in rows if str(row.get("code")) in quote_by_code)
    stale_quotes = 0
    history_gap_days = (live_day - prev_trade_date).days
    missing_as_of = sum(
        1
        for row in rows
        if (quote := quote_by_code.get(str(row.get("code")))) is not None
        and getattr(quote, "as_of", None) is None
    )
    coverage: dict[str, Any] = {
        "requested": requested,
        "quotes": quote_count,
        "missing_quotes": max(0, requested - quote_count),
        "ratio": round(quote_count / requested, 4) if requested else None,
        "failed_batches": int(failed_batches),
        "empty_codes": len(empty_set),
        "missing_as_of": missing_as_of,
    }
    gaps: list[str] = []
    if failed_batches:
        gaps.append("screen.live.quotes_partial")
    if missing_as_of:
        gaps.append("screen.live.quote_as_of_missing")

    cap_items = list((box_days_caps or {}).items())

    for row in rows:
        code = str(row.get("code"))
        quote = quote_by_code.get(code)
        price = _positive_float(getattr(quote, "price", None)) if quote is not None else None
        history = list(history_bars.get(code, ()))
        history_close = float(history[-1].close) if history else None
        prev_close = (
            _positive_float(getattr(quote, "prev_close", None)) if quote is not None else None
        ) or history_close
        is_st = bool(row.get("is_st"))
        name = str(row.get("name") or "")
        limit = float(limit_pct(code, "ST" if is_st else name))

        # 实时查询里不可用的字段一律清空，绝不把 T-1 值当今日。
        for field in _FIELDS_TO_CLEAR:
            row[field] = None
        row["is_limit_up"] = False
        row["is_limit_down"] = False
        row["prev_close"] = prev_close
        row["volume_ratio"] = None
        row["amplitude"] = None
        row["gap_pct"] = None
        row["change_pct_1d"] = None
        row["change_pct_3d"] = None
        row["change_pct_5d"] = None
        row["open"] = None
        row["high"] = None
        row["low"] = None
        row["close"] = None
        row["volume"] = None
        row["amount"] = None
        row["turnover_rate"] = None
        row["float_cap"] = None
        row["_live_quote_missing"] = quote is None or price is None
        row["_live_quote_as_of"] = None
        row["_live_quote_stale"] = False

        # 默认先清掉 P1 物化值（停牌/无快照的票不能留着 T-1 指标）
        for spec in MATERIALIZED_SPECS:
            row[spec.id] = None
        for field, cap in cap_items:
            row[override_key(field, cap)] = None

        if quote is None or price is None:
            row["is_suspended"] = True if failed_batches == 0 else None
            if code not in empty_set and failed_batches:
                row["is_suspended"] = None
            continue

        row["is_suspended"] = False
        quote_as_of_value = (
            to_cn(quote.as_of) if getattr(quote, "as_of", None) is not None else moment
        )
        row["_live_quote_as_of"] = quote_as_of_value
        if quote_as_of_value < stale_cutoff:
            row["_live_quote_stale"] = True
            stale_quotes += 1
        # 上市天数按自然日推进到 live_day（底行是 T-1 的口径）。
        if row.get("list_days") is not None:
            row["list_days"] = int(row["list_days"]) + max(0, history_gap_days)
        q_open = _positive_float(getattr(quote, "open", None))
        q_high = _positive_float(getattr(quote, "high", None))
        q_low = _positive_float(getattr(quote, "low", None))
        q_volume = _opt_int(getattr(quote, "volume", None))
        q_amount = _opt_float(getattr(quote, "amount", None))
        q_ratio = _positive_float(getattr(quote, "volume_ratio", None))
        change_pct = _opt_float(getattr(quote, "change_pct", None))
        if change_pct is None and prev_close is not None and prev_close > 0:
            change_pct = price / prev_close - 1.0

        float_shares = _opt_float(row.get("float_share"))
        turnover = (
            q_volume / float_shares
            if q_volume is not None and float_shares is not None and float_shares > 0
            else None
        )

        row.update(
            {
                "close": price,
                "open": q_open,
                "high": q_high,
                "low": q_low,
                "prev_close": prev_close,
                "change_pct_1d": change_pct,
                "change_pct_3d": _change_over(price, history, 3),
                "change_pct_5d": _change_over(price, history, 5),
                "volume": q_volume,
                "amount": q_amount,
                "turnover_rate": turnover,
                "amplitude": (
                    (q_high - q_low) / prev_close
                    if q_high is not None
                    and q_low is not None
                    and prev_close is not None
                    and prev_close > 0
                    else None
                ),
                "gap_pct": (
                    (q_open - prev_close) / prev_close
                    if q_open is not None and prev_close is not None and prev_close > 0
                    else None
                ),
                "volume_ratio": q_ratio,
                "float_cap": (
                    price * float_shares
                    if float_shares is not None and float_shares > 0
                    else None
                ),
            }
        )
        if change_pct is not None:
            row["is_limit_up"] = change_pct >= limit - _LIMIT_TOL
            row["is_limit_down"] = change_pct <= -limit + _LIMIT_TOL

        # 历史 Bar 到 T-1 为止；今日合成 Bar 的 close=现价、volume=当日累计量。
        # box_* 窗口 / vol_mult 分母 / box_days 起点都不含这根合成 Bar（注册表 shift=1）。
        synthetic_high = q_high if q_high is not None else price
        synthetic_low = q_low if q_low is not None else price
        synthetic_volume = float(q_volume) if q_volume is not None else 0.0
        series = [
            *history,
            Bar(live_day, synthetic_high, synthetic_low, price, synthetic_volume),
        ]
        computed = compute_indicators(series)
        for spec in MATERIALIZED_SPECS:
            if q_volume is None and spec.base_field == "volume":
                row[spec.id] = None
                continue
            if q_high is None and spec.formula == "drawdown_from_high":
                row[spec.id] = None
                continue
            raw = computed.get(spec.id)
            if raw is None:
                row[spec.id] = None
            elif spec.dtype == "int":
                row[spec.id] = _opt_int(raw)
            else:
                row[spec.id] = _opt_float(raw)
        for field, cap in cap_items:
            capped_spec = INDICATOR_BY_NAME.get(field)
            if capped_spec is None or cap is None:
                row[override_key(field, cap)] = None
                continue
            capped = replace(capped_spec, params={**capped_spec.params, "amp_cap": cap})
            raw = compute_indicators(series, specs=[capped]).get(field)
            row[override_key(field, cap)] = _opt_int(raw) if raw is not None else None

    # 截面排名用覆盖后的实时值（全市场，不是过滤后的候选）。
    compute_cross_ranks(rows)
    as_of = quote_as_of(quotes) or moment
    version_material = "|".join(
        [
            live_day.isoformat(),
            prev_trade_date.isoformat(),
            str(len(rows)),
            as_of.isoformat(),
            ",".join(sorted(quote_by_code)[:3]),
        ]
    )
    coverage["stale_quotes"] = stale_quotes
    coverage["with_as_of"] = quote_count - missing_as_of
    if stale_quotes:
        gaps.append("screen.live.quote_stale_partial")
    data_version = hashlib.sha1(version_material.encode()).hexdigest()[:16]
    return LiveOverlayResult(
        rows=list(rows),
        data_version=data_version,
        gaps=tuple(gaps),
        coverage=coverage,
        quote_as_of=as_of,
    )


__all__ = [
    "LIVE_QUOTE_MAX_AGE_SECONDS",
    "UNSUPPORTED_LIVE_FIELDS",
    "LiveOverlayResult",
    "apply_live_overlay",
    "ensure_live_fields_supported",
    "live_field_supported",
    "quote_as_of",
    "quotes_stale",
]
