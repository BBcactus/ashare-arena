"""选股形态：纯函数谓词 + 可注册条件表（analysis 域）。

为什么是「纯函数 + 一次装窗口」而不是把条件写成 SQL：
1. 条件要能任意组合（AND/OR）、共享同一批日线。SQL 拼装会让每种组合都生成一条
   大查询，条件越多越难审；这里只查一次窗口，Python 侧组合。
2. 谓词不碰数据库，正例/反例/边界可以用构造出来的 Bar 精确钉住，不受真库某天
   行情形态影响。
3. 新增条件 = 往 `CONDITION_SPECS` 注册一个 `ConditionSpec`，不改查询与路由。

**防未来函数**：`PatternContext.bars` 是「新 → 旧」，`bars[0]` 就是 `as_of` 当日；
所有谓词只能读 `bars[0]` 及更早的 `bars[1:]`，窗口内不存在 `as_of` 之后的数据。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date

#: 成交额反推股数与库里 volume 差到 1/50 以下，判定该行 volume 是按「手」入库。
#: 正常交易日 `volume * close ≈ amount`（收盘价 vs 当日均价，误差通常 <20%）。
VOLUME_UNIT_RATIO = 0.02


@dataclass(frozen=True, slots=True)
class Bar:
    """一根不复权日线（与 kline_daily 原价口径一致）。"""

    trade_date: date
    open: float
    high: float
    low: float
    close: float
    volume: int
    amount: float | None = None
    change_pct: float | None = None


@dataclass(frozen=True, slots=True)
class PatternOptions:
    """筛选参数默认值；每个都写进 docs/pattern-screening.md。"""

    vol_ratio: float = 2.0
    vol_window: int = 5
    high_window: int = 20
    pullback_days: int = 10
    pullback_ma: int = 5
    min_limit_days: int = 1


@dataclass(frozen=True, slots=True)
class PatternContext:
    """一只股票在 `as_of` 之前（含当日）的窗口事实。

    - `bars`：新 → 旧，`bars[0].trade_date == as_of_trade_date`；
    - `recent_trade_dates`：全市场交易日，新 → 旧，含当日（用于「最近 N 日」）；
    - `limit_up`：该股窗口内每个涨停日的连板数（来源 `zt_pool.limit_days`）。
    """

    code: str
    bars: tuple[Bar, ...]
    as_of_trade_date: date
    prev_trade_date: date | None
    recent_trade_dates: tuple[date, ...]
    limit_up: Mapping[date, int]


@dataclass(frozen=True, slots=True)
class ConditionResult:
    """条件求值结果：命中 / 未命中 / 数据不足（新股、停牌）。"""

    hit: bool = False
    reason: str | None = None
    insufficient: bool = False


MISS = ConditionResult()
INSUFFICIENT = ConditionResult(insufficient=True)


def _hit(reason: str) -> ConditionResult:
    return ConditionResult(hit=True, reason=reason)


ConditionFn = Callable[[PatternContext, PatternOptions], ConditionResult]
RequiredBarsFn = Callable[[PatternOptions], int]


@dataclass(frozen=True, slots=True)
class ConditionSpec:
    """一个可注册条件：名字、口径、需要多少根日线、怎么判定。"""

    name: str
    title: str
    definition: str
    required_bars: RequiredBarsFn
    evaluate: ConditionFn


def normalize_volume(volume: int, close: float, amount: float | None) -> tuple[int, bool]:
    """把「按手入库」的成交量归一成股。

    返回 `(归一后的 volume, 是否发生归一)`。只在成交额与 `volume*close` 相差
    50 倍以上时触发（2026-11-20 全市场 volume 按手入库，见 changelog），
    正常行原样返回；amount 缺失时不做猜测。
    """
    if amount is None or amount <= 0 or volume <= 0 or close <= 0:
        return volume, False
    if volume * close < amount * VOLUME_UNIT_RATIO:
        return volume * 100, True
    return volume, False


def moving_average(bars: Sequence[Bar], window: int, *, offset: int = 0) -> float | None:
    """`bars[offset:offset+window]` 的收盘均价；根数不够返回 None（不拿 0 充数）。"""
    if window <= 0 or len(bars) < offset + window:
        return None
    total = sum(bar.close for bar in bars[offset : offset + window])
    return total / window


def _above_ma(period: int) -> ConditionFn:
    def evaluate(ctx: PatternContext, _opts: PatternOptions) -> ConditionResult:
        ma = moving_average(ctx.bars, period)
        if ma is None:
            return INSUFFICIENT
        close = ctx.bars[0].close
        if close >= ma:
            return _hit(f"收盘 {close:.2f} ≥ MA{period} {ma:.2f}")
        return MISS

    return evaluate


def _evaluate_volume_breakout(ctx: PatternContext, opts: PatternOptions) -> ConditionResult:
    need = max(opts.vol_window + 1, opts.high_window + 1)
    if len(ctx.bars) < need:
        return INSUFFICIENT
    today = ctx.bars[0]
    prior = ctx.bars[1:]
    avg_volume = sum(bar.volume for bar in prior[: opts.vol_window]) / opts.vol_window
    if avg_volume <= 0:
        # 前 N 日全无成交（长期停牌刚复牌）：分母为 0，不能把「放量」判成无穷大。
        return INSUFFICIENT
    prior_high = max(bar.close for bar in prior[: opts.high_window])
    ratio = today.volume / avg_volume
    if ratio + 1e-9 >= opts.vol_ratio and today.close > prior_high:
        return _hit(
            f"量比 {ratio:.2f} 倍 ≥ {opts.vol_ratio:g}"
            f"（前 {opts.vol_window} 日均量 {avg_volume / 1e4:.0f} 万股），"
            f"收盘 {today.close:.2f} 创 {opts.high_window} 日新高（前高 {prior_high:.2f}）"
        )
    return MISS


def _evaluate_first_yin(ctx: PatternContext, opts: PatternOptions) -> ConditionResult:
    if ctx.prev_trade_date is None or len(ctx.bars) < 2:
        return INSUFFICIENT
    if ctx.bars[1].trade_date != ctx.prev_trade_date:
        # 前一交易日该股停牌/无日线：无法确认昨日是否涨停，报数据不足而不是「不是首阴」。
        return INSUFFICIENT
    limit_days = ctx.limit_up.get(ctx.prev_trade_date)
    if limit_days is None or limit_days < opts.min_limit_days:
        return MISS
    today = ctx.bars[0]
    if today.close < today.open:
        return _hit(
            f"前一交易日 {ctx.prev_trade_date.isoformat()} 涨停（{limit_days} 板），"
            f"当日收阴（开 {today.open:.2f} → 收 {today.close:.2f}）"
        )
    return MISS


def _evaluate_pullback(ctx: PatternContext, opts: PatternOptions) -> ConditionResult:
    ma = moving_average(ctx.bars, opts.pullback_ma)
    if ma is None:
        return INSUFFICIENT
    recent = set(ctx.recent_trade_dates[1 : opts.pullback_days + 1])
    recent_limit_ups = [
        (day, days)
        for day, days in ctx.limit_up.items()
        if day in recent and days >= opts.min_limit_days
    ]
    if not recent_limit_ups:
        return MISS
    today = ctx.bars[0]
    if today.low <= ma <= today.close:
        last_day, last_days = max(recent_limit_ups)
        return _hit(
            f"最近 {opts.pullback_days} 日内 {last_day.isoformat()} 涨停（{last_days} 板），"
            f"当日最低 {today.low:.2f} 回踩 MA{opts.pullback_ma} {ma:.2f}、"
            f"收盘 {today.close:.2f} 未破"
        )
    return MISS


def _build_registry() -> dict[str, ConditionSpec]:
    specs: list[ConditionSpec] = []
    for period in (5, 10, 20):
        specs.append(
            ConditionSpec(
                name=f"above_ma{period}",
                title=f"站上 {period} 日线",
                definition=f"当日收盘 ≥ {period} 日简单算术均线（含当日收盘，等于也算站上）",
                required_bars=lambda _opts, p=period: p,
                evaluate=_above_ma(period),
            )
        )
    specs.append(
        ConditionSpec(
            name="volume_breakout",
            title="放量新高",
            definition=(
                "当日成交量 ≥ vol_ratio × 前 vol_window 日均量（不含当日）"
                "且当日收盘 > 前 high_window 日最高收盘（不含当日）"
            ),
            required_bars=lambda o: max(o.vol_window + 1, o.high_window + 1),
            evaluate=_evaluate_volume_breakout,
        )
    )
    specs.append(
        ConditionSpec(
            name="first_yin",
            title="首阴",
            definition=(
                "前一交易日涨停（zt_pool 连板数 ≥ min_limit_days），"
                "当日收阴（收盘 < 开盘）"
            ),
            required_bars=lambda _o: 2,
            evaluate=_evaluate_first_yin,
        )
    )
    specs.append(
        ConditionSpec(
            name="pullback_to_ma",
            title="回踩均线不破",
            definition=(
                "最近 pullback_days 个交易日内有涨停（zt_pool 连板数 ≥ min_limit_days），"
                "当日最低价 ≤ pullback_ma 日均线且收盘 ≥ 该均线"
            ),
            required_bars=lambda o: o.pullback_ma,
            evaluate=_evaluate_pullback,
        )
    )
    return {spec.name: spec for spec in specs}


#: 条件名 → 谓词。加条件只改这里（以及 docs/pattern-screening.md 的口径表）。
CONDITION_SPECS: Mapping[str, ConditionSpec] = _build_registry()

#: 展示字段 `volume_ratio` 总是用前 vol_window 日均量，最少需要 vol_window+1 根。
DISPLAY_MIN_BARS = 6
