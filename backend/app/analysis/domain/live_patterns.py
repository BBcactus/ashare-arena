"""盘中选股形态注册表（analysis domain，S2）。

与 `patterns.py` 分开的理由：`patterns.py` 的原料是**已定格日线**（`kline_daily`
窗口），盘中扫描的原料是「20 根已完成日线箱体 + 当前快照价量」。把半日 bar 塞进
`patterns.py` 会污染全站日线口径，所以这里另起一个只服务盘中的小注册表：

- `LiveScreenRow`：一只票的箱体 + 当前快照（用例从 history + quote 拼出来）；
- `LiveThresholds`：阈值来自 env（`settings.screen_live_*`），不进数据源页；
- `LivePatternSpec.evaluate(row, thresholds)`：命中返回 `LiveMatch`，否则 `None`。

口径与 `indicators.py` 的 `box_high_20/box_low_20/box_amp_20` 完全一致（窗口
`T-20..T-1`，不含扫描日；振幅是 ratio，0.2 = 20%）。新增形态只需在
`LIVE_PATTERN_SPECS` 里登记一条，调度与落库不用改。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

#: 第一版唯一形态：现价突破 20 根已完成日线的箱体上沿。
BOX_BREAKOUT_20 = "box_breakout_20"


@dataclass(frozen=True, slots=True)
class LiveScreenRow:
    """一只票的求值原料：箱体（历史）+ 当前快照（盘中）。"""

    code: str
    name: str
    is_st: bool
    box_high: Decimal
    box_low: Decimal
    box_amp: Decimal
    price: Decimal | None = None
    change_pct: Decimal | None = None
    volume_ratio: Decimal | None = None
    volume: int | None = None
    amount: Decimal | None = None
    as_of: datetime | None = None


@dataclass(frozen=True, slots=True)
class LiveThresholds:
    """形态阈值（env 配置的解析结果；Decimal 避免浮点边界抖动）。"""

    #: 量比下限（东财 f10，multiple）
    vol_ratio_min: Decimal = Decimal("1.5")
    #: 箱体振幅下限/上限（ratio）
    box_amp_min: Decimal = Decimal("0.03")
    box_amp_max: Decimal = Decimal("0.25")
    #: 成交额下限（元）
    amount_min: Decimal = Decimal(10_000_000)
    #: 是否把 ST 也纳入（默认排除）
    include_st: bool = False

    def __post_init__(self) -> None:
        if self.box_amp_min > self.box_amp_max:
            raise ValueError("box_amp_min 不能大于 box_amp_max")
        if self.vol_ratio_min <= 0 or self.amount_min <= 0:
            raise ValueError("量比与成交额阈值必须为正")


@dataclass(frozen=True, slots=True)
class LiveMatch:
    """一次命中：指标留作 payload / 测试断言，`reason` 给人看。"""

    metrics: Mapping[str, float] = field(default_factory=dict)
    reason: str = ""


@dataclass(frozen=True, slots=True)
class LivePatternSpec:
    """一个盘中形态：名字（落库 `pattern` 列）+ 人类可读定义 + 求值函数。"""

    name: str
    title: str
    definition: str
    evaluate: Callable[[LiveScreenRow, LiveThresholds], LiveMatch | None]


def evaluate_box_breakout_20(
    row: LiveScreenRow, thresholds: LiveThresholds = LiveThresholds()
) -> LiveMatch | None:
    """C1–C7：现价严格高于箱体上沿 + 量比 / 振幅 / 成交额 / 非 ST / 有价。

    缺数据一律**不放行**（缺数据不当 0，也不当"满足"）：调用方另行把
    `price_missing` / `volume_ratio_missing` 记进 gap。
    """
    if row.price is None or row.price <= 0:  # C7
        return None
    if row.price <= row.box_high:  # C1 严格大于
        return None
    if row.volume_ratio is None or row.volume_ratio < thresholds.vol_ratio_min:  # C2
        return None
    if row.box_amp < thresholds.box_amp_min:  # C4
        return None
    if row.box_amp > thresholds.box_amp_max:  # C3
        return None
    if row.amount is None or row.amount < thresholds.amount_min:  # C5
        return None
    if row.is_st and not thresholds.include_st:  # C6
        return None
    if row.box_high <= 0:
        return None

    break_pct = row.price / row.box_high - 1
    return LiveMatch(
        metrics={
            "break_pct": float(break_pct),
            "volume_ratio": float(row.volume_ratio),
            "box_amp": float(row.box_amp),
            "amount": float(row.amount),
        },
        reason=(
            f"现价 {row.price} 高于箱体上沿 {row.box_high}"
            f"（+{break_pct:.2%}），量比 {row.volume_ratio}"
        ),
    )


LIVE_PATTERN_SPECS: tuple[LivePatternSpec, ...] = (
    LivePatternSpec(
        name=BOX_BREAKOUT_20,
        title="箱体突破（20 日）",
        definition=(
            "最近 20 根已完成日线的最高价为箱体上沿；现价严格高于上沿、量比 ≥ 1.5、"
            "箱体振幅 3%–25%、成交额 ≥ 1000 万、非 ST，视为当日盘中突破"
        ),
        evaluate=evaluate_box_breakout_20,
    ),
)

_BY_NAME: dict[str, LivePatternSpec] = {spec.name: spec for spec in LIVE_PATTERN_SPECS}


def get_live_pattern(name: str) -> LivePatternSpec | None:
    """按落库名取形态；未知形态返回 None（调用方转 404 / 跳过）。"""
    return _BY_NAME.get(name)


def live_pattern_names() -> tuple[str, ...]:
    return tuple(_BY_NAME)
