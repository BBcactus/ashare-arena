"""Alembic autogenerate 的对象过滤器。

只为一件事存在：**备份表不是 schema 的一部分**，不能被 `alembic check` /
`alembic revision --autogenerate` 当成「模型里已删除、库需要 DROP」的漂移。

约定：手工建的数据备份表一律命名为 `*_bak_*`（如
`margin_north_daily_bak_20261124`）。它们是被删列/被改口径时的数据副本，代码里
0 引用；删不删由 owner 决定——真要删时写显式迁移（并同步删掉/收窄本豁免），
而不是让 autogenerate 自动生成一条 DROP。
"""
from __future__ import annotations

from typing import Any

__all__ = ["BACKUP_TABLE_MARKER", "autogenerate_include_object", "is_backup_table_name"]

# 命名约定里唯一的标记：表名中段出现 `_bak_`。不用 `backup` 之类更宽的子串——
# 正常业务表叫 `backup_orders` 不能被误伤。
BACKUP_TABLE_MARKER = "_bak_"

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

    规则刻意窄：只排除 `*_bak_*` 表，以及挂在它们身上的列/索引/约束；
    其他任何对象（包括名字里带 `backup` 的正常表）都原样参与 diff。
    """
    del reflected, compare_to  # 豁免只看名字与归属，不看反射来源/目标对象

    if type_ == "table":
        return not is_backup_table_name(name or "")

    if type_ in _SUBOBJECT_TYPES:
        parent = _parent_table_name(obj)
        if parent is not None and is_backup_table_name(parent):
            return False

    return True
