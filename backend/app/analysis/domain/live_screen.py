"""盘中选股扫描的领域模型（analysis domain，S1）。

三个概念刻意分开，避免把「历史箱体」「当日命中事实」混成一个可变结构：

- `LiveScreenHistoryRow` / `LiveScreenHistory`：从 `kline_daily` 现算的最近 20 根
  **已完成**日线箱体（`T-20..T-1`，不含扫描日），S2 求值只读它，不读物化表；
- `LiveScreenHit`：`screen_live_hit` 的一行事实（同日同票去重后的首见/最近一拍）。

口径与 `indicators.py` 的 `box_high_20/box_low_20/box_amp_20` 完全一致：
`box_amp = (box_high - box_low) / box_low`，ratio（0.2 = 20%），不是百分数。
"""
from __future__ import annotations

from dataclasses import dataclass, field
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


@dataclass(frozen=True, slots=True)
class LiveScreenCoverage:
    """那一拍扫描的覆盖率（S3 读路径原样透出 `task_run.result.coverage` 的四个字段）。

    **不是**命中数：`requested` 是全市场待扫只数，`history_short` / `failed_batches` /
    `price_missing` 是「本拍有多少票没参与求值」的缺口计数。四个字段都可能是
    `None`——历史任务行被清理、或该日没有成功扫描时，缺数据不当 0。
    """

    requested: int | None = None
    history_short: int | None = None
    failed_batches: int | None = None
    price_missing: int | None = None

    def to_dict(self) -> dict[str, int | None]:
        return {
            "requested": self.requested,
            "history_short": self.history_short,
            "failed_batches": self.failed_batches,
            "price_missing": self.price_missing,
        }


@dataclass(frozen=True, slots=True)
class LiveScreenView:
    """S3 读视图：某交易日某形态的命中列表 + 覆盖率（`GET /screen/live` 的 data）。

    `trade_date` 为 `None` 表示「库里还没有任何扫描命中」，此时 `hits` 为空、
    `as_of` 为 `None`——不用今天冒充，调用方按空态处理。
    `as_of` 取命中行里最新的上游快照时点（`max(hit.as_of)`），不是 `now()`：
    盘中列表要能说清「这行价格是几点拍的」。
    """

    pattern: str
    trade_date: date | None = None
    as_of: datetime | None = None
    hits: tuple[LiveScreenHit, ...] = ()
    coverage: LiveScreenCoverage = field(default_factory=LiveScreenCoverage)

    def to_dict(self) -> dict[str, object]:
        return {
            "trade_date": self.trade_date.isoformat() if self.trade_date else None,
            "pattern": self.pattern,
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "hits": [_hit_payload(hit) for hit in self.hits],
            "coverage": self.coverage.to_dict(),
        }


def _text(value: Decimal | None) -> str | None:
    """Decimal 统一落 JSON 字符串（与 S2 事件 payload 同口径，前端按 number 解析）。"""
    return None if value is None else str(value)


def _moment(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _hit_payload(hit: LiveScreenHit) -> dict[str, object]:
    """单条命中：字段名与 `screen_live_hit` 列一一对应（前端按列名直取）。"""
    return {
        "trade_date": hit.trade_date.isoformat(),
        "pattern": hit.pattern,
        "code": hit.code,
        "name": hit.name,
        "price": _text(hit.price),
        "change_pct": _text(hit.change_pct),
        "volume_ratio": _text(hit.volume_ratio),
        "volume": hit.volume,
        "amount": _text(hit.amount),
        "box_high": _text(hit.box_high),
        "box_low": _text(hit.box_low),
        "box_amp": _text(hit.box_amp),
        "break_pct": _text(hit.break_pct),
        "is_st": hit.is_st,
        "first_seen_at": _moment(hit.first_seen_at),
        "last_seen_at": _moment(hit.last_seen_at),
        "hit_count": hit.hit_count,
        "max_break_pct": _text(hit.max_break_pct),
        "max_volume_ratio": _text(hit.max_volume_ratio),
        "as_of": _moment(hit.as_of),
        "ingested_at": _moment(hit.ingested_at),
        "event_published_at": _moment(hit.event_published_at),
    }


__all__ = [
    "LiveScreenCoverage",
    "LiveScreenHistory",
    "LiveScreenHistoryRow",
    "LiveScreenHit",
    "LiveScreenView",
]
