"""盘中选股扫描的领域模型（analysis domain，S1）。

三个概念刻意分开，避免把「历史箱体」「当日命中事实」混成一个可变结构：

- `LiveScreenHistoryRow` / `LiveScreenHistory`：从 `kline_daily` 现算的最近 20 根
  **已完成**日线箱体（`T-20..T-1`，不含扫描日），S2 求值只读它，不读物化表；
- `LiveScreenHit`：`screen_live_hit` 的一行事实（同日同票去重后的首见/最近一拍）。

口径与 `indicators.py` 的 `box_high_20/box_low_20/box_amp_20` 完全一致：
`box_amp = (box_high - box_low) / box_low`，ratio（0.2 = 20%），不是百分数。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class LiveScreenHistoryRow:
    """一只股票的 20 日箱体（20 根 bar 全在，`count(*)=20` 已保证）。"""

    code: str
    name: str
    is_st: bool
    box_high: Decimal
    box_low: Decimal
    box_amp: Decimal
    bars: int


@dataclass(frozen=True, slots=True)
class LiveScreenHistory:
    """一次扫描的箱体截面。`trade_dates` 是所用 20 个交易日（升序）。

    `short_bars` 是窗口内 bar 不足 20 根、因此没进 `rows` 的票数（次新/长期
    停牌）。它只用于上报 gap，不参与求值——缺数据不当 0。
    """

    rows: tuple[LiveScreenHistoryRow, ...] = ()
    trade_dates: tuple[date, ...] = ()
    short_bars: int = 0

    def by_code(self) -> dict[str, LiveScreenHistoryRow]:
        return {row.code: row for row in self.rows}

    def get(self, code: str) -> LiveScreenHistoryRow | None:
        """单只查箱体；扫描每拍要对几千只做逐条判断，调用方自己建索引更快。"""
        for row in self.rows:
            if row.code == code:
                return row
        return None

    def __len__(self) -> int:
        return len(self.rows)


@dataclass(frozen=True, slots=True)
class LiveScreenHit:
    """`screen_live_hit` 的一行（S1 落库形状，S2 由 `ScanLiveScreen` 构造）。

    `hit_count` / `max_break_pct` / `max_volume_ratio` / `event_published_at` 是
    冲突更新维护的列：`upsert` 只增 `hit_count`、`max_*` 取大，落库后由
    `list_unpublished` 原样读回。
    """

    trade_date: date
    pattern: str
    code: str
    name: str
    price: Decimal
    box_high: Decimal
    first_seen_at: datetime
    last_seen_at: datetime
    as_of: datetime
    ingested_at: datetime
    change_pct: Decimal | None = None
    volume_ratio: Decimal | None = None
    volume: int | None = None
    amount: Decimal | None = None
    box_low: Decimal | None = None
    box_amp: Decimal | None = None
    break_pct: Decimal | None = None
    is_st: bool = False
    event_published_at: datetime | None = None
    hit_count: int = 1
    max_break_pct: Decimal | None = None
    max_volume_ratio: Decimal | None = None


__all__ = [
    "LiveScreenHistory",
    "LiveScreenHistoryRow",
    "LiveScreenHit",
]
