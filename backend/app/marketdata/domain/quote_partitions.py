"""`quote_tick` / `quote_book` 日分区与保留期的纯规则（零 IO、零框架）。

为什么按现有 `ts` 列做 RANGE 分区、不新增 `trade_date` 列：
- 两张表的主键是 `(code, ts)`，写入用 `ON CONFLICT (code, ts) DO NOTHING` 幂等；
  PostgreSQL 分区表的唯一约束必须包含分区键，按 `ts` 分区时现有主键可直接保留，
  按 `trade_date` 分区则主键得改成 `(code, ts, trade_date)`，唯一语义变弱、还要回填。
- 现有读写查询本来就按 `ts` 范围过滤（`ts >= day_start` / `ts BETWEEN ...`），
  范围分区可以直接裁剪，不改变调用方。

分区边界按 Asia/Shanghai 自然日切（A 股交易日口径）；子表名
`quote_tick_YYYYMMDD` / `quote_book_YYYYMMDD`。不建 DEFAULT 分区：写错日期必须
响亮失败，而不是悄悄落进一个永远清不掉的兜底分区。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.time import CN_TZ, to_cn

#: 按交易日分区的两张明细表（顺序固定，供 advisory lock 槽位与展示排序用）。
QUOTE_PARTITION_TABLES: tuple[str, ...] = ("quote_tick", "quote_book")

#: 明细保留期默认值：5 个交易日（设计稿 §4.10）。
DEFAULT_RETENTION_DAYS = 5

_PARTITION_PATTERN = re.compile(r"^quote_(?:tick|book)_(\d{8})$")


def partition_name(table: str, day: date) -> str:
    """`quote_tick` + 2026-12-24 → `quote_tick_20261224`。"""
    if table not in QUOTE_PARTITION_TABLES:
        raise ValueError(f"不支持分区的表：{table}")
    return f"{table}_{day.strftime('%Y%m%d')}"


def partition_day(table: str, name: str) -> date | None:
    """从子表名反解分区日；不是本表日分区（如手工改名/未来后缀）返回 None。"""
    if table not in QUOTE_PARTITION_TABLES:
        raise ValueError(f"不支持分区的表：{table}")
    match = _PARTITION_PATTERN.match(name)
    if match is None or not name.startswith(f"{table}_"):
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%d").date()
    except ValueError:
        return None


def partition_day_of(ts: datetime) -> date:
    """某条行情时点（`ts`）应落入的上海自然日分区。"""
    return to_cn(ts).date()


def partition_bounds(day: date) -> tuple[datetime, datetime]:
    """分区 `[start, end)`：上海自然日 00:00 到下一天 00:00（带时区）。"""
    start = datetime.combine(day, time.min, tzinfo=CN_TZ)
    return start, start + timedelta(days=1)


def retention_cutoff(today: date, retention_days: int = DEFAULT_RETENTION_DAYS) -> date:
    """保留期截止日（含）：早于该日的分区才可删除。

    按**交易日历**回数 `retention_days` 个交易日，周末/节假日不计入、也不会成为
    cutoff。`today` 自身非交易日时，先回退到最近一个交易日再起算。
    """
    if retention_days < 1:
        raise ValueError("retention_days 必须 >= 1，否则会把当前交易日的分区也当成过期")
    cutoff = today
    while not is_trading_day(cutoff):
        cutoff -= timedelta(days=1)
    remaining = retention_days - 1
    while remaining > 0:
        cutoff -= timedelta(days=1)
        if is_trading_day(cutoff):
            remaining -= 1
    return cutoff


@dataclass(frozen=True, slots=True)
class QuotePartition:
    """一张分区子表的标识；`day is None` 表示名字不是本表日分区。"""

    table: str
    name: str
    day: date | None

    def to_fact(self) -> dict[str, str | None]:
        return {
            "table": self.table,
            "partition": self.name,
            "day": self.day.isoformat() if self.day is not None else None,
        }


@dataclass(frozen=True, slots=True)
class RetentionPlan:
    """清理计划：可删候选 / 保留 / 跳过（非交易日、无法识别）四组。"""

    cutoff: date
    candidates: tuple[QuotePartition, ...]
    kept: tuple[QuotePartition, ...]
    skipped_non_trading: tuple[QuotePartition, ...]
    skipped_unrecognized: tuple[QuotePartition, ...]


def plan_retention(
    partitions: Iterable[QuotePartition],
    *,
    today: date,
    retention_days: int = DEFAULT_RETENTION_DAYS,
) -> RetentionPlan:
    """纯函数：按交易日历与截止日把分区分成四组。

    - `day >= cutoff`（含当前日、未来日）→ kept，永不删除当前/未过期分区；
    - `day < cutoff` 但落在非交易日 → skipped_non_trading；
    - `day < cutoff` 且是交易日 → candidates；
    - 名字不是本表日分区 → skipped_unrecognized（不碰）。
    """
    cutoff = retention_cutoff(today, retention_days)
    candidates: list[QuotePartition] = []
    kept: list[QuotePartition] = []
    skipped_non_trading: list[QuotePartition] = []
    skipped_unrecognized: list[QuotePartition] = []
    for partition in sorted(partitions, key=lambda item: (item.table, item.name)):
        if partition.day is None:
            skipped_unrecognized.append(partition)
        elif partition.day >= cutoff:
            kept.append(partition)
        elif not is_trading_day(partition.day):
            skipped_non_trading.append(partition)
        else:
            candidates.append(partition)
    return RetentionPlan(
        cutoff=cutoff,
        candidates=tuple(candidates),
        kept=tuple(kept),
        skipped_non_trading=tuple(skipped_non_trading),
        skipped_unrecognized=tuple(skipped_unrecognized),
    )
