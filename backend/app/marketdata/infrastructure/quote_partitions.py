"""`quote_tick` / `quote_book` 的日分区建区辅助（PostgreSQL 声明式分区）。

调用时机：写入前由 `SqlQuoteSnapshotRepository` 按本批行的上海自然日调用
`ensure_quote_partitions`，保证当天分区存在；运维/脚本也可单独调用。

并发安全：只读快路径先查 `pg_inherits`；缺分区时对 `(表, 日期)` 取
`pg_advisory_xact_lock`（事务级，提交/回滚自动释放），拿到锁后复查一次再建，
多实例同时写新一天只会有一个真正执行 `CREATE TABLE ... PARTITION OF`。

DDL 不能带绑定参数，所以子表名与边界字面量都由 `partition_name` /
`partition_bounds` 生成并校验，外部只传 `table`（白名单）与 `day: date`。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketdata.domain.quote_partitions import (
    QUOTE_PARTITION_TABLES,
    partition_bounds,
    partition_name,
)

#: 两参数 advisory lock 的命名空间（固定常量，避免与迁移锁/其它模块撞键）。
_ADVISORY_NAMESPACE = 1364213588
_TABLE_SLOTS = {table: index for index, table in enumerate(QUOTE_PARTITION_TABLES)}


def _lock_key(table: str, day: date) -> int:
    return day.toordinal() * len(QUOTE_PARTITION_TABLES) + _TABLE_SLOTS[table]


async def _partition_exists(session: AsyncSession, table: str, name: str) -> bool:
    result = await session.execute(
        text(
            "SELECT EXISTS ("
            "  SELECT 1"
            "  FROM pg_class c"
            "  JOIN pg_namespace n ON n.oid = c.relnamespace"
            "  JOIN pg_inherits i ON i.inhrelid = c.oid"
            "  JOIN pg_class p ON p.oid = i.inhparent"
            "  WHERE n.nspname = current_schema()"
            "    AND p.relname = :table"
            "    AND c.relname = :name"
            ")"
        ),
        {"table": table, "name": name},
    )
    return bool(result.scalar())


def _bound_literal(value) -> str:
    from datetime import UTC

    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S+00")


async def ensure_quote_partition(session: AsyncSession, table: str, day: date) -> bool:
    """确保 `table` 在 `day`（上海自然日）的分区存在；返回本次是否新建。"""
    if table not in _TABLE_SLOTS:
        raise ValueError(f"不支持分区的表：{table}")
    name = partition_name(table, day)
    if await _partition_exists(session, table, name):
        return False
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, :key)"),
        {"namespace": _ADVISORY_NAMESPACE, "key": _lock_key(table, day)},
    )
    if await _partition_exists(session, table, name):
        return False
    start, end = partition_bounds(day)
    await session.execute(
        text(
            f"CREATE TABLE {name} PARTITION OF {table} "
            f"FOR VALUES FROM ('{_bound_literal(start)}') "
            f"TO ('{_bound_literal(end)}')"
        )
    )
    return True


async def ensure_quote_partitions(
    session: AsyncSession, table: str, days: Iterable[date]
) -> list[str]:
    """按日期升序确保一批分区存在；返回本次新建的子表名（已存在的不列）。"""
    created: list[str] = []
    for day in sorted(set(days)):
        if await ensure_quote_partition(session, table, day):
            created.append(partition_name(table, day))
    return created
