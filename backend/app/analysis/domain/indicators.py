"""通用选股指标层：声明式注册表 + 求值引擎（S8，需求文档 v0.1 §5）。

**注册表是唯一事实来源**：新增一个窗口（如 `ma100`、`vol_mult_60`）只往
`_CONFIGS` 加一行配置，`screen_fields`、DSL、物化、查询都会自动跟上。引擎只认
`type + formula` 这两个「族」维度：新增**公式族**（expr / sector_agg）才需要改引擎，
那属于 S9/S10。

三种使用方式（同一份配置、同一份数学）：

1. `compute_indicators(bars)`——单票全历史，物化与黄金样本复算用；
2. `build_indicator_rows(bars_by_code, dates)`——批量按日物化；
3. `compute_cross_ranks(rows)`——截面排名（当日全市场），查询时算、不入库。

口径（owner 裁定，2026-12-10）：
- `vol_mult{n} = volume[t] / mean(volume[t-n..t-1])`，窗口**不含扫描日**（shift=1）；
- `box_high/low/amp{n}` 窗口 `t-n..t-1`（箱体 = 之前横盘），同样不含扫描日；
- `change_pct_{n}d = close[t] / close[t-n] - 1`（含扫描日两端，共 n 个间隔）；
- `box_days{n}` = 以 t-1 结尾、振幅 < `amp_cap`（默认 0.15）的最长连续窗口长度，无 → 0；
- 不复权，与 `screen_query` 读 `kline_daily` 的口径一致（`adjust` 开关留后续）。

**空值安全是硬约束**：数据不足 `min_bars` 一律 `None`（进 `missing`），绝不返回 0。
停牌日没有 bar，调用方不写物化行、查询侧留空——0 会把「歇了一天」误判成「没量」。
"""
from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from statistics import fmean, pstdev
from typing import Any, Final

MAX_WINDOW: Final = 250
MAX_SHIFT: Final = 250

#: 注册表允许的 type。`expr` / `sector_agg` 是预留接口（S9/S10），本片不实现求值。
VALID_TYPES: Final[frozenset[str]] = frozenset(
    {"window_stat", "window_ratio", "window_range", "rolling_rule", "cross_rank", "expr", "sector_agg"}
)
#: 会物化进 `fact_indicator_daily` 的类型：每只票按自己的日线算，与当日全市场无关。
#: `cross_rank`（查询时算）、`sector_agg`（联表 serving）、`expr`（未开放）都不物化。
MATERIALIZED_TYPES: Final[frozenset[str]] = frozenset(
    {"window_stat", "window_ratio", "window_range", "rolling_rule"}
)
VALID_AGG: Final[frozenset[str]] = frozenset({"mean", "sum", "max", "min", "std", "last", "ema"})

#: null_policy：数据不足（次新/上市不满窗口） / 当日无 bar（停牌） / 截面无值 /
#: 板块无归属或板块当日无行情（`sector_agg`）。
NULL_INSUFFICIENT: Final = "insufficient_history"
NULL_NO_BAR: Final = "no_bar"
NULL_NOT_RANKED: Final = "not_ranked"
NULL_SECTOR_MISSING: Final = "sector_missing"
VALID_NULL_POLICIES: Final[frozenset[str]] = frozenset(
    {NULL_INSUFFICIENT, NULL_NO_BAR, NULL_NOT_RANKED, NULL_SECTOR_MISSING}
)

BOX_DAYS_DEFAULT_AMP_CAP: Final = 0.15


@dataclass(frozen=True, slots=True)
class Bar:
    """物化/求值用的最小日线：只要箱体与量能需要的四列。"""

    trade_date: date
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True, slots=True)
class IndicatorSpec:
    """一个指标的完整配置（需求文档 §5.0 的注册项）。"""

    id: str
    label: str
    category: str
    type: str
    base_field: str
    window: int | None
    shift: int
    agg: str | None
    dtype: str
    unit: str
    min_bars: int
    null_policy: str
    source_tables: tuple[str, ...]
    formula: str = ""
    params: Mapping[str, Any] = field(default_factory=dict)
    description: str = ""

    def __post_init__(self) -> None:
        if self.type not in VALID_TYPES:
            raise ValueError(f"指标 {self.id} 的 type 非法：{self.type}")
        if self.window is not None and not 1 <= self.window <= MAX_WINDOW:
            raise ValueError(f"指标 {self.id} 的 window 越界：{self.window}")
        if not 0 <= self.shift <= MAX_SHIFT:
            raise ValueError(f"指标 {self.id} 的 shift 越界：{self.shift}")
        if self.agg is not None and self.agg not in VALID_AGG:
            raise ValueError(f"指标 {self.id} 的 agg 非法：{self.agg}")
        if self.null_policy not in VALID_NULL_POLICIES:
            raise ValueError(f"指标 {self.id} 的 null_policy 非法：{self.null_policy}")
        if self.min_bars < 0:
            raise ValueError(f"指标 {self.id} 的 min_bars 不能为负")

    @property
    def materialized(self) -> bool:
        """是否落 `fact_indicator_daily`（截面排名/板块聚合在查询时算）。"""
        return self.type in MATERIALIZED_TYPES

    def to_registry(self) -> dict[str, Any]:
        """按需求文档 §5.0 的注册项形状序列化（接口预留，便于以后外置配置）。"""
        return {
            "id": self.id,
            "label": self.label,
            "category": self.category,
            "type": self.type,
            "base_field": self.base_field,
            "window": self.window,
            "shift": self.shift,
            "agg": self.agg,
            "dtype": self.dtype,
            "unit": self.unit,
            "min_bars": self.min_bars,
            "null_policy": self.null_policy,
            "source_tables": list(self.source_tables),
            "formula": self.formula,
            "params": dict(self.params),
            "description": self.description,
        }


def _cfg(
    id_: str,
    label: str,
    type_: str,
    base: str,
    window: int | None,
    *,
    formula: str = "",
    agg: str | None = None,
    dtype: str = "ratio",
    unit: str = "ratio",
    min_bars: int | None = None,
    shift: int = 0,
    null_policy: str = NULL_INSUFFICIENT,
    source: tuple[str, ...] = ("kline_daily",),
    category: str = "quote",
    params: Mapping[str, Any] | None = None,
    description: str = "",
) -> dict[str, Any]:
    """一行配置 = 一个指标。`min_bars` 缺省取 window（不含扫描日的族显式传 n+1）。"""
    return {
        "id": id_,
        "label": label,
        "category": category,
        "type": type_,
        "base_field": base,
        "window": window,
        "shift": shift,
        "agg": agg,
        "dtype": dtype,
        "unit": unit,
        "min_bars": window if min_bars is None and window is not None else (min_bars or 0),
        "null_policy": null_policy,
        "source_tables": source,
        "formula": formula,
        "params": dict(params or {}),
        "description": description,
    }


#: ---------- 注册表（加指标只改这里） ----------
_CONFIGS: list[dict[str, Any]] = []

# window_stat：窗口含扫描日
for _n in (5, 10, 20, 60):
    _CONFIGS.append(
        _cfg(f"ma{_n}", f"{_n}日均线", "window_stat", "close", _n, agg="mean",
             dtype="number", unit="yuan", min_bars=_n,
             description=f"最近 {_n} 个交易日收盘价简单均值（含扫描日）")
    )
for _n in (12, 26):
    _CONFIGS.append(
        _cfg(f"ema{_n}", f"EMA{_n}", "window_stat", "close", _n, agg="ema",
             dtype="number", unit="yuan", min_bars=_n,
             description=f"收盘价的 {_n} 日指数移动平均（含扫描日，SMA 起算）")
    )
for _n in (5, 10, 20, 60):
    _CONFIGS.append(
        _cfg(f"vol_ma{_n}", f"{_n}日均量", "window_stat", "volume", _n, agg="mean",
             dtype="number", unit="shares", min_bars=_n,
             description=f"最近 {_n} 个交易日成交量均值（含扫描日）")
    )

# window_ratio：vol_mult / change 不含扫描日（shift=1），up/drawdown 含扫描日
for _n in (5, 10, 20, 60):
    _CONFIGS.append(
        _cfg(f"vol_mult_{_n}", f"{_n}日均量倍数", "window_ratio", "volume", _n,
             formula="prev_mean", shift=1, min_bars=_n + 1, dtype="ratio",
             description=f"当日量 ÷ 前 {_n} 日均量（窗口不含当日）；>1 放量")
    )
for _n in (2, 10, 20, 60):
    _CONFIGS.append(
        _cfg(f"change_pct_{_n}d", f"{_n}日涨跌幅", "window_ratio", "close", _n,
             formula="change", shift=_n, min_bars=_n + 1, dtype="ratio",
             description=f"close[t]/close[t-{_n}]-1；与 change_pct_1d 同口径")
    )
for _n in (20, 60):
    _CONFIGS.append(
        _cfg(f"up_from_low_{_n}", f"距{_n}日低点涨幅", "window_ratio", "close", _n,
             formula="up_from_low", min_bars=_n, dtype="ratio",
             description=f"close[t]/min(close[t-{_n}+1..t])-1")
    )
for _n in (20, 60):
    _CONFIGS.append(
        _cfg(f"drawdown_from_high_{_n}", f"距{_n}日高点回撤", "window_ratio", "high", _n,
             formula="drawdown_from_high", min_bars=_n, dtype="ratio",
             description=f"close[t]/max(high[t-{_n}+1..t])-1；<=0")
    )

# window_range：箱体不含扫描日
for _n in (20, 60):
    _CONFIGS.append(
        _cfg(f"box_high_{_n}", f"{_n}日箱体上沿", "window_range", "high", _n,
             formula="box_high", shift=1, min_bars=_n, dtype="number", unit="yuan",
             description=f"max(high[t-{_n}..t-1])；不含当日")
    )
for _n in (20, 60):
    _CONFIGS.append(
        _cfg(f"box_low_{_n}", f"{_n}日箱体下沿", "window_range", "low", _n,
             formula="box_low", shift=1, min_bars=_n, dtype="number", unit="yuan",
             description=f"min(low[t-{_n}..t-1])；不含当日")
    )
for _n in (20, 60):
    _CONFIGS.append(
        _cfg(f"box_amp_{_n}", f"{_n}日箱体振幅", "window_range", "high", _n,
             formula="box_amp", shift=1, min_bars=_n, dtype="ratio",
             description=f"(box_high_{_n}-box_low_{_n})/box_low_{_n}")
    )

# rolling_rule：箱体天数
for _n in (20, 60):
    _CONFIGS.append(
        _cfg(f"box_days_{_n}", f"{_n}日箱体天数", "rolling_rule", "close", _n,
             formula="box_days", shift=1, min_bars=1, dtype="int", unit="days",
             params={"amp_cap": BOX_DAYS_DEFAULT_AMP_CAP},
             description="以 t-1 结尾、振幅<amp_cap 的最长连续窗口；无 → 0")
    )

# cross_rank：当日全市场截面（查询时算，不入库）
_RANK_BASES: Final[tuple[tuple[str, str, str, tuple[str, ...]], ...]] = (
    ("volume_ratio", "量比", "fund", ("fact_valuation",)),
    ("vol_mult_20", "20日均量倍数", "quote", ("fact_indicator_daily",)),
    ("change_pct_1d", "当日涨跌幅", "quote", ("kline_daily",)),
    ("turnover_rate", "换手率", "quote", ("kline_daily",)),
    ("box_amp_20", "20日箱体振幅", "quote", ("fact_indicator_daily",)),
    ("float_cap", "流通市值", "valuation", ("fact_valuation",)),
)
for _base, _label, _category, _source in _RANK_BASES:
    _CONFIGS.append(
        _cfg(f"rank_{_base}", f"{_label}排名", "cross_rank", _base, None,
             dtype="int", unit="rank", min_bars=0, null_policy=NULL_NOT_RANKED,
             source=_source, category=_category,
             description=f"当日全市场按 {_base} 降序的并列名次（1=最大）")
    )
    _CONFIGS.append(
        _cfg(f"pct_rank_{_base}", f"{_label}分位", "cross_rank", _base, None,
             dtype="ratio", unit="ratio", min_bars=0, null_policy=NULL_NOT_RANKED,
             source=_source, category=_category,
             description=f"{_base} 的当日分位（0..1，1=最大）")
    )

#: sector_agg：板块聚合（S9）。引擎只登记口径与字段目录，取数在
#: `screen_repository._load_sector`（联 sector_member/snapshot + flow + daily + zt_pool）。
#: 口径（owner 裁定）：默认 kind=concept；多概念取「命中板块里当日涨幅最高者」；
#: 可用 `sector_kind` / `sector_name` 锁定；历史日期按当日及之前最近的成分快照。
_SECTOR_AGG_REQUIRED_TABLES: Final[tuple[str, ...]] = (
    "sector_member",
    "sector_member_snapshot",
    "sector_meta",
    "sector_flow_daily",
    "sector_daily",
    "zt_pool",
)
_SECTOR_AGG_CONFIGS: Final[tuple[dict[str, Any], ...]] = (
    _cfg(
        "sector_change_pct", "板块当日涨幅", "sector_agg", "sector.change_pct", None,
        dtype="ratio", unit="ratio", min_bars=0, null_policy=NULL_SECTOR_MISSING,
        source=_SECTOR_AGG_REQUIRED_TABLES, category="sector",
        params={"kind_default": "concept"},
        description="所属板块当日涨幅（默认概念；多概念取涨幅最高者）；小数 0.02=2%",
    ),
    _cfg(
        "sector_zt_count", "板块涨停家数", "sector_agg", "sector.zt_count", None,
        dtype="int", unit="count", min_bars=0, null_policy=NULL_SECTOR_MISSING,
        source=_SECTOR_AGG_REQUIRED_TABLES, category="sector",
        params={"kind_default": "concept"},
        description="所属板块当日涨停家数（zt_pool ∩ 板块成分，现算不读上游合计）",
    ),
    _cfg(
        "sector_main_net", "板块主力净额", "sector_agg", "sector.main_net", None,
        dtype="money", unit="yuan", min_bars=0, null_policy=NULL_SECTOR_MISSING,
        source=_SECTOR_AGG_REQUIRED_TABLES, category="sector",
        params={"kind_default": "concept"},
        description="所属板块当日主力净流入，元；正=净买入",
    ),
    _cfg(
        "sector_crowd", "板块拥挤度", "sector_agg", "sector.crowd", None,
        dtype="ratio", unit="multiple", min_bars=0, null_policy=NULL_SECTOR_MISSING,
        source=_SECTOR_AGG_REQUIRED_TABLES, category="sector",
        params={"kind_default": "concept", "window_days": 5},
        description=(
            "板块成交额占比 ÷ 前 5 个已收盘交易日占比均值（>1 放量；不含当天，"
            "不足 5 日为空）；口径同 sector_daily.crowd"
        ),
    ),
    _cfg(
        "sector_water_30", "板块自身水位（30日）", "sector_agg", "sector.water_30", None,
        dtype="ratio", unit="multiple", min_bars=0, null_policy=NULL_SECTOR_MISSING,
        source=_SECTOR_AGG_REQUIRED_TABLES, category="sector",
        params={"kind_default": "concept", "window_days": 30},
        description=(
            "所属板块当日成交额占比 ÷ 前 30 个已收盘交易日占比均值（1=回到自身常态，"
            ">1 放量）。限定：①情绪/涨停方向，不是价格水位；②仅行业板块有效"
            "（概念板块 IC≈0.009，噪声）；③对次日板块涨跌是**负** IC（均值回归），"
            "不要当追涨或择时信号"
        ),
    ),
    _cfg(
        "sector_rank", "板块涨幅排名", "sector_agg", "sector.rank", None,
        dtype="int", unit="rank", min_bars=0, null_policy=NULL_SECTOR_MISSING,
        source=_SECTOR_AGG_REQUIRED_TABLES, category="sector",
        params={"kind_default": "concept"},
        description="所属板块当日涨幅在同 kind 板块中的降序名次（1=最强，并列取最小名次）",
    ),
)
_CONFIGS.extend(_SECTOR_AGG_CONFIGS)

INDICATOR_SPECS: Final[tuple[IndicatorSpec, ...]] = tuple(IndicatorSpec(**cfg) for cfg in _CONFIGS)
INDICATOR_BY_NAME: Final[dict[str, IndicatorSpec]] = {s.id: s for s in INDICATOR_SPECS}
MATERIALIZED_SPECS: Final[tuple[IndicatorSpec, ...]] = tuple(
    s for s in INDICATOR_SPECS if s.materialized
)
MATERIALIZED_COLUMNS: Final[tuple[str, ...]] = tuple(s.id for s in MATERIALIZED_SPECS)
RANK_SPECS: Final[tuple[IndicatorSpec, ...]] = tuple(s for s in INDICATOR_SPECS if s.type == "cross_rank")
#: 板块聚合字段（S9）：不物化，查询时由 `screen_repository` 联表装配。
SECTOR_AGG_SPECS: Final[tuple[IndicatorSpec, ...]] = tuple(
    s for s in INDICATOR_SPECS if s.type == "sector_agg"
)

_OVERLAP = set(INDICATOR_BY_NAME) & {
    "close", "volume", "change_pct_1d", "change_pct_3d", "change_pct_5d", "turnover_rate",
    "amplitude", "volume_ratio", "float_cap", "pe_ttm", "pb", "total_cap",
}
if _OVERLAP:  # 与 P0 字段重名会让 DSL 解析分叉，宁可启动即报错
    raise RuntimeError(f"指标名与 P0 字段冲突：{sorted(_OVERLAP)}")
if len({s.id for s in INDICATOR_SPECS}) != len(INDICATOR_SPECS):
    raise RuntimeError("指标注册表存在重复 id")


#: ---------- 求值引擎 ----------
def _base_values(bars: Sequence[Bar], base: str) -> list[float]:
    if base == "close":
        return [float(b.close) for b in bars]
    if base == "high":
        return [float(b.high) for b in bars]
    if base == "low":
        return [float(b.low) for b in bars]
    if base == "volume":
        return [float(b.volume) for b in bars]
    raise ValueError(f"未知 base_field：{base}")


def _ema(values: Sequence[float], n: int) -> float | None:
    if len(values) < n:
        return None
    alpha = 2.0 / (n + 1.0)
    value = fmean(values[:n])  # SMA 种子，与通达信/东财一致
    for v in values[n:]:
        value = alpha * v + (1.0 - alpha) * value
    return value


def _agg(values: Sequence[float], agg: str) -> float | None:
    if not values:
        return None
    if agg == "mean":
        return fmean(values)
    if agg == "sum":
        return float(sum(values))
    if agg == "max":
        return float(max(values))
    if agg == "min":
        return float(min(values))
    if agg == "std":
        return float(pstdev(values)) if len(values) > 1 else 0.0
    if agg == "last":
        return float(values[-1])
    raise ValueError(f"未知 agg：{agg}")


def _compute(spec: IndicatorSpec, bars: Sequence[Bar]) -> float | int | None:
    n = spec.window or 0
    if n < 1:
        return None
    if len(bars) < spec.min_bars:
        return None
    series = _base_values(bars, spec.base_field)

    if spec.type == "window_stat":
        if spec.agg == "ema":
            return _ema(series, n)
        return _agg(series[-n:], spec.agg or "mean")

    if spec.type == "window_ratio":
        if spec.formula == "prev_mean":
            if len(bars) < n + 1:
                return None
            denom = fmean(series[-n - 1 : -1])
            return series[-1] / denom if denom > 0 else None
        if spec.formula == "change":
            if len(bars) < n + 1:
                return None
            base = series[-n - 1]
            return series[-1] / base - 1.0 if base > 0 else None
        if spec.formula == "up_from_low":
            low = min(_base_values(bars[-n:], "close"))
            return series[-1] / low - 1.0 if low > 0 else None
        if spec.formula == "drawdown_from_high":
            high = max(_base_values(bars[-n:], "high"))
            return series[-1] / high - 1.0 if high > 0 else None
        return None

    if spec.type == "window_range":
        window = bars[-n - 1 : -1]
        if len(window) < n:
            return None
        highs = _base_values(window, "high")
        lows = _base_values(window, "low")
        if spec.formula == "box_high":
            return max(highs)
        if spec.formula == "box_low":
            return min(lows)
        if spec.formula == "box_amp":
            low = min(lows)
            return (max(highs) - low) / low if low > 0 else None
        return None

    if spec.type == "rolling_rule" and spec.formula == "box_days":
        amp_cap = float(spec.params.get("amp_cap", BOX_DAYS_DEFAULT_AMP_CAP))
        best = 0
        high = float("-inf")
        low = float("inf")
        start = len(bars) - 2  # 以 t-1 结尾往前扩窗
        for idx in range(start, max(start - n, -1), -1):
            high = max(high, float(bars[idx].high))
            low = min(low, float(bars[idx].low))
            if low <= 0:
                break
            if (high - low) / low < amp_cap:
                best += 1
            else:
                break
        return best

    return None


def compute_indicators(
    bars: Sequence[Bar], *, specs: Sequence[IndicatorSpec] = MATERIALIZED_SPECS
) -> dict[str, float | int | None]:
    """单票全历史（按日期升序、最后一个是扫描日）→ {指标: 值}。

    数据不足的指标一律 `None`；停牌日由调用方跳过（不传空 bar）。
    """
    return {spec.id: _compute(spec, bars) for spec in specs}


def rank_values(values: Mapping[str, float | None]) -> dict[str, int | None]:
    """降序并列名次（competition ranking：并列取最小名次，后继跳号）。"""
    present = sorted(
        ((v, k) for k, v in values.items() if v is not None), key=lambda kv: (-kv[0], kv[1])
    )
    out: dict[str, int | None] = {k: None for k in values}
    rank = 0
    previous: float | None = None
    for position, (value, code) in enumerate(present, start=1):
        if position == 1 or value != previous:
            rank = position  # 并列保持上一个名次
        previous = value
        out[code] = rank
    return out


def _pct_rank(values: Mapping[str, float | None], ranks: Mapping[str, int | None]) -> dict[str, float | None]:
    n = sum(1 for v in values.values() if v is not None)
    out: dict[str, float | None] = {}
    for code, rank in ranks.items():
        if rank is None or n <= 1:
            out[code] = 1.0 if (rank is not None and n == 1) else None
        else:
            out[code] = 1.0 - (rank - 1) / (n - 1)
    return out


def compute_cross_ranks(rows: Iterable[dict[str, Any]]) -> None:
    """就地写入 `rank_*` / `pct_rank_*`（当日全市场截面）。"""
    materialized = list(rows)
    for base, _label, _category, _source in _RANK_BASES:
        values = {str(row.get("code")): _as_float(row.get(base)) for row in materialized}
        ranks = rank_values(values)
        pcts = _pct_rank(values, ranks)
        for row in materialized:
            code = str(row.get("code"))
            row[f"rank_{base}"] = ranks.get(code)
            row[f"pct_rank_{base}"] = pcts.get(code)


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def build_indicator_rows(
    bars_by_code: Mapping[str, Sequence[Bar]], target_dates: Iterable[date]
) -> dict[date, list[dict[str, Any]]]:
    """批量物化：每天一行一只票。停牌日无 bar → 不写行（查询侧 null，不是 0）。"""
    wanted = sorted(set(target_dates))
    out: dict[date, list[dict[str, Any]]] = {day: [] for day in wanted}
    for code in sorted(bars_by_code):
        bars = bars_by_code[code]
        index = {bar.trade_date: i for i, bar in enumerate(bars)}
        for day in wanted:
            i = index.get(day)
            if i is None:
                continue
            values = compute_indicators(bars[: i + 1])
            out[day].append({"code": code, "trade_date": day, **values})
    for day in wanted:
        out[day].sort(key=lambda row: str(row["code"]))
    return out


def data_version_for(day: date, rows: Sequence[Mapping[str, Any]]) -> str:
    """物化版本 = 输入 code 集合的指纹（与行情快照的 `data_version` 分开记）。"""
    codes = sorted(str(row.get("code")) for row in rows)
    material = "|".join((day.isoformat(), str(len(codes)), ",".join(codes[:3])))
    return hashlib.sha1(material.encode()).hexdigest()[:16]
