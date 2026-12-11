"""Alembic autogenerate 的对象过滤器（`alembic check` / `revision --autogenerate`）。

两条豁免规则，都刻意窄，且都不掩盖普通表的真实漂移：

1. **备份表不是 schema**：手工建的数据备份表一律命名为 `*_bak_*`
   （如 `margin_north_daily_bak_20261124`）。它们是被删列/被改口径时的数据副本，
   代码里 0 引用；删不删由 owner 决定——真要删时写显式迁移（并同步删掉/收窄本
   豁免），而不是让 autogenerate 自动生成一条 DROP。
2. **声明式分区的子表不是独立 schema 对象**：`CREATE TABLE ... PARTITION OF`
   建出的子表（含其分区索引）列形状永远跟随父表，metadata 里没有对应物是正常的，
   不能被逐张报成 `remove_table`。子表清单由 `env.py` 连库后从 `pg_inherits` +
   `pg_class.relispartition` 读出，经 `set_partition_child_tables()` 注入——
   **按库里的分区事实判定，不按表名前缀一刀切**。只跳子表、父表仍参与 diff：
   父表没登记模型时照样报 `remove_table`，不会静默漏表。
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

__all__ = [
    "BACKUP_TABLE_MARKER",
    "autogenerate_include_object",
    "is_backup_table_name",
    "is_partition_child_table",
    "set_partition_child_tables",
]

# 命名约定里唯一的标记：表名中段出现 `_bak_`。不用 `backup` 之类更宽的子串——
# 正常业务表叫 `backup_orders` 不能被误伤。
BACKUP_TABLE_MARKER = "_bak_"

#: 声明式分区子表名（env.py 通过 set_partition_child_tables 注入；默认空 = 不豁免）。
_PARTITION_CHILD_TABLES: frozenset[str] = frozenset()

# autogenerate 对表本身调用一次 include_object，随后还会对挂在表上的子对象
# （列 / 索引 / 各类约束）各调用一次。子对象靠 `object.table` 找回父表。
_SUBOBJECT_TYPES = frozenset(
    {
        "column",
        "index",
        "unique_constraint",
        "foreign_key_constraint",
        "check_constraint",
    }
)


def is_backup_table_name(name: str) -> bool:
    """表名是否符合 `*_bak_*` 备份表命名约定。"""
    return BACKUP_TABLE_MARKER in name


def set_partition_child_tables(names: Iterable[str]) -> None:
    """登记本次 diff 要豁免的分区子表（env.py 连库后调用；传空集合复位）。"""
    global _PARTITION_CHILD_TABLES
    _PARTITION_CHILD_TABLES = frozenset(names)


def is_partition_child_table(name: str) -> bool:
    """是否已登记为声明式分区的子表（只有 env.py 从 pg_inherits 注入的才算）。"""
    return name in _PARTITION_CHILD_TABLES


def _parent_table_name(obj: Any) -> str | None:
    table = getattr(obj, "table", None)
    return getattr(table, "name", None) if table is not None else None


def autogenerate_include_object(
    obj: Any,
    name: str | None,
    type_: str,
    reflected: bool,
    compare_to: Any,
) -> bool:
    """Alembic `include_object` 钩子：False = 这个对象不参与 diff。

    规则刻意窄：只排除 `*_bak_*` 表与已登记的分区子表，以及挂在它们身上的
    列/索引/约束；其他任何对象（包括名字里带 `backup` 的正常表、普通分区父表）
    都原样参与 diff。
    """
    del reflected, compare_to  # 豁免只看名字与归属，不看反射来源/目标对象

    if type_ == "table":
        return not (
            is_backup_table_name(name or "") or is_partition_child_table(name or "")
        )

    if type_ in _SUBOBJECT_TYPES:
        parent = _parent_table_name(obj)
        if parent is not None and (
            is_backup_table_name(parent) or is_partition_child_table(parent)
        ):
            return False

    return True
