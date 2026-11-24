"""选股形态筛选用例（analysis 域，只读）。

链路：装一次 `kline_daily` 窗口 + `zt_pool` 涨停事实 → 逐票跑可注册谓词 →
按条件组合（all/any）过滤 → 排序 → 交给路由分页。

口径与参数默认值见 `docs/pattern-screening.md`；谓词实现见 `domain/patterns.py`。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol

from app.analysis.domain.patterns import (
    CONDITION_SPECS,
    DISPLAY_MIN_BARS,
    Bar,
    ConditionSpec,
    PatternContext,
    PatternOptions,
)
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import KLINE_READY, snapshot_as_of

EVIDENCE = (
    "形态筛选=基于 kline_daily 不复权日线（当日及之前）+ zt_pool 涨停事实；"
    "只用 as_of 当日及之前的数据，窗口内没有未来数据；"
    "成交量为股（按手入库的异常行已用 amount/close 归一，见 fact.volume_unit_fixed_bars）"
)

MATCH_MODES = ("all", "any")
SORT_FIELDS = ("change_pct", "volume_ratio", "amount", "close", "hit_count", "code")
DIRECTIONS = ("asc", "desc")

#: 参数上限：窗口越大，单次加载的日线根数越多；60 根足够覆盖 MA60 以内的常用形态。
MAX_WINDOW = 60
MAX_VOL_RATIO = 20.0
MAX_LIMIT_DAYS = 10


@dataclass(frozen=True, slots=True)
class StockMeta:
    """筛选结果要展示的证券静态信息（来源 securities）。"""

    code: str
    name: str
    market: str | None = None
    board: str | None = None


@dataclass(frozen=True, slots=True)
class PatternUniverse:
    """某交易日的筛选原料：全市场股票 + 各自窗口日线 + 窗口内涨停事实。"""

    trade_date: date
    prev_trade_date: date | None
    recent_trade_dates: tuple[date, ...]
    stocks: Mapping[str, StockMeta]
    bars: dict[str, tuple[Bar, ...]]
    limit_up: Mapping[str, Mapping[date, int]] = field(default_factory=dict)
    volume_unit_fixed_bars: int = 0


class PatternMarketPort(Protocol):
    """读 marketdata 事实的 port；实现见 infrastructure/pattern_repository.py。"""

    async def latest_trade_date(self) -> date | None: ...

    async def load(
        self, trade_date: date, *, lookback: int, limit_up_lookback: int
    ) -> PatternUniverse | None:
        """装某交易日窗口；该日没有日线数据时返回 None（调用方转 gap）。"""
        ...


@dataclass(frozen=True, slots=True)
class ScreenRequest:
    trade_date: date | None
    conditions: tuple[str, ...]
    match: str = "all"
    sort: str = "change_pct"
    direction: str = "desc"
    options: PatternOptions = field(default_factory=PatternOptions)


def _invalid(message: str, **detail: Any) -> InvalidArgument:
    return InvalidArgument(message, code="invalid_argument.pattern_screen", detail=detail)


def resolve_conditions(raw: Sequence[str]) -> tuple[ConditionSpec, ...]:
    """解析 `conditions=a,b`；未知条件/重复/空列表都显式 422，不静默忽略。"""
    names: list[str] = []
    for chunk in raw:
        for name in str(chunk).split(","):
            cleaned = name.strip()
            if cleaned and cleaned not in names:
                names.append(cleaned)
    if not names:
        raise _invalid("conditions 不能为空，至少传一个条件名", available=sorted(CONDITION_SPECS))
    unknown = [name for name in names if name not in CONDITION_SPECS]
    if unknown:
        raise _invalid(
            f"未知条件 {unknown}",
            available=sorted(CONDITION_SPECS),
        )
    return tuple(CONDITION_SPECS[name] for name in names)


def validate_options(options: PatternOptions) -> None:
    for name in ("vol_window", "high_window", "pullback_days", "pullback_ma"):
        value = getattr(options, name)
        if not 1 <= value <= MAX_WINDOW:
            raise _invalid(f"{name} 必须在 1..{MAX_WINDOW}", **{name: value})
    if not 1 <= options.min_limit_days <= MAX_LIMIT_DAYS:
        raise _invalid(
            f"min_limit_days 必须在 1..{MAX_LIMIT_DAYS}",
            min_limit_days=options.min_limit_days,
        )
    if not 1.0 <= options.vol_ratio <= MAX_VOL_RATIO:
        raise _invalid(
            f"vol_ratio 必须在 1..{MAX_VOL_RATIO:g}",
            vol_ratio=options.vol_ratio,
        )


def _volume_ratio(bars: Sequence[Bar], window: int) -> float | None:
    if len(bars) < window + 1:
        return None
    prior = bars[1 : window + 1]
    avg = sum(bar.volume for bar in prior) / window
    return bars[0].volume / avg if avg > 0 else None


def _sort_items(items: list[dict[str, Any]], sort: str, direction: str) -> list[dict[str, Any]]:
    """按字段排序；空值恒排最后，同值按代码升序（分页结果稳定）。"""
    if sort == "code":
        return sorted(items, key=lambda item: item["code"], reverse=direction == "desc")
    empty = [item for item in items if item[sort] is None]
    present = [item for item in items if item[sort] is not None]
    present.sort(key=lambda item: item["code"])
    present.sort(key=lambda item: item[sort], reverse=direction == "desc")
    empty.sort(key=lambda item: item["code"])
    return present + empty


class ScreenPatterns:
    """按条件名组合筛选全市场，返回带命中原因的排序结果。"""

    def __init__(self, market: PatternMarketPort) -> None:
        self._market = market

    async def execute(self, request: ScreenRequest) -> ToolResult:
        specs = resolve_conditions(request.conditions)
        options = request.options
        validate_options(options)
        if request.match not in MATCH_MODES:
            raise _invalid(f"match 必须是 {MATCH_MODES}", match=request.match)
        if request.sort not in SORT_FIELDS:
            raise _invalid(f"sort 必须是 {SORT_FIELDS}", sort=request.sort)
        if request.direction not in DIRECTIONS:
            raise _invalid(f"direction 必须是 {DIRECTIONS}", direction=request.direction)

        pullback_active = any(spec.name == "pullback_to_ma" for spec in specs)
        lookback = max(
            DISPLAY_MIN_BARS,
            options.vol_window + 1,
            *(spec.required_bars(options) for spec in specs),
        )
        if pullback_active:
            lookback = max(lookback, options.pullback_days + 1)
        limit_up_lookback = options.pullback_days if pullback_active else 1

        day = request.trade_date or await self._market.latest_trade_date()
        if day is None:
            return missing(
                "kline_daily 没有任何日线数据，无法筛选（先跑历史回补）",
                evidence=EVIDENCE,
            )
        universe = await self._market.load(
            day, lookback=lookback, limit_up_lookback=limit_up_lookback
        )
        if universe is None:
            latest = await self._market.latest_trade_date()
            tail = f"（库内最新交易日 {latest.isoformat()}）" if latest else ""
            return missing(
                f"{day.isoformat()} 没有日线数据{tail}；可能不是交易日或当日日线尚未采集",
                evidence=EVIDENCE,
            )

        items: list[dict[str, Any]] = []
        insufficient_count = 0
        for code, bars in universe.bars.items():
            meta = universe.stocks.get(code)
            if meta is None or not bars or bars[0].trade_date != universe.trade_date:
                continue
            ctx = PatternContext(
                code=code,
                bars=bars,
                as_of_trade_date=universe.trade_date,
                prev_trade_date=universe.prev_trade_date,
                recent_trade_dates=universe.recent_trade_dates,
                limit_up=universe.limit_up.get(code, {}),
            )
            hits: list[dict[str, str]] = []
            insufficient = False
            for spec in specs:
                result = spec.evaluate(ctx, options)
                if result.insufficient:
                    insufficient = True
                    continue
                if result.hit:
                    hits.append({"condition": spec.name, "reason": result.reason or ""})
            if insufficient:
                insufficient_count += 1
            passed = len(hits) == len(specs) if request.match == "all" else bool(hits)
            if not passed:
                continue
            today = bars[0]
            items.append(
                {
                    "code": code,
                    "name": meta.name,
                    "market": meta.market,
                    "board": meta.board,
                    "close": round(today.close, 2),
                    "change_pct": today.change_pct,
                    "volume_ratio": (
                        None
                        if (ratio := _volume_ratio(bars, options.vol_window)) is None
                        else round(ratio, 4)
                    ),
                    "amount": None if today.amount is None else round(today.amount, 2),
                    "hit_count": len(hits),
                    "hits": hits,
                }
            )

        items = _sort_items(items, request.sort, request.direction)
        fact: dict[str, Any] = {
            "trade_date": universe.trade_date.isoformat(),
            "conditions": [spec.name for spec in specs],
            "match": request.match,
            "sort": request.sort,
            "direction": request.direction,
            "options": {
                "vol_ratio": options.vol_ratio,
                "vol_window": options.vol_window,
                "high_window": options.high_window,
                "pullback_days": options.pullback_days,
                "pullback_ma": options.pullback_ma,
                "min_limit_days": options.min_limit_days,
            },
            "universe_count": len(universe.bars),
            "insufficient_history_count": insufficient_count,
            "volume_unit_fixed_bars": universe.volume_unit_fixed_bars,
            "items": items,
        }
        return ok(fact, evidence=EVIDENCE, as_of=snapshot_as_of(day, KLINE_READY))
