"""`*_bak_*` 备份表的 autogenerate 豁免（item 230 / 2c）。

备份表是**数据**不是 schema：它只存在于开发库，模型里没有，autogenerate 会把它
报成 `remove_table`。豁免规则必须窄——只认表名里的 `_bak_` 中缀，不碰任何正常表。
"""
from __future__ import annotations

import ast
import pathlib

from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    Table,
    UniqueConstraint,
)

from app.shared.infra.autogenerate_filters import (
    autogenerate_include_object,
    is_backup_table_name,
)

ENV_PY = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "env.py"

BAK_TABLE = "margin_north_daily_bak_20261124"


def _table(name: str, metadata: MetaData | None = None) -> Table:
    return Table(name, metadata if metadata is not None else MetaData(), Column("id", Integer))


def _included(obj: object, name: str | None, type_: str) -> bool:
    return autogenerate_include_object(obj, name, type_, True, None)


# ---- 表名规则 ----------------------------------------------------------


def test_backup_table_names_follow_marker() -> None:
    assert is_backup_table_name("margin_north_daily_bak_20261124")
    assert is_backup_table_name("foo_bak_20260101")
    assert not is_backup_table_name("backup_orders")  # 含 backup，不含 `_bak_`
    assert not is_backup_table_name("margin_north_daily")  # 原型表
    assert not is_backup_table_name("orders")


def test_backup_tables_are_exempt_but_their_prototypes_are_not() -> None:
    for name in ("margin_north_daily_bak_20261124", "foo_bak_20260101"):
        table = _table(name)
        assert _included(table, name, "table") is False

    for name in ("backup_orders", "margin_north_daily"):
        table = _table(name)
        assert _included(table, name, "table") is True


# ---- 子对象：索引 / 约束 / 列 ------------------------------------------


def test_index_on_backup_table_is_exempt() -> None:
    table = _table(BAK_TABLE)
    index = Index("ix_margin_north_daily_bak_20261124_trade_date", table.c.id)
    assert _included(index, index.name, "index") is False


def test_index_on_normal_table_is_included() -> None:
    table = _table("margin_north_daily")
    index = Index("ix_margin_north_daily_trade_date", table.c.id)
    assert _included(index, index.name, "index") is True


def test_constraints_on_backup_table_are_exempt() -> None:
    metadata = MetaData()
    parent = _table("orders", metadata)
    table = Table(
        BAK_TABLE,
        metadata,
        Column("id", Integer),
        UniqueConstraint("id", name="uq_bak_id"),
        CheckConstraint("id > 0", name="ck_bak_id"),
        ForeignKeyConstraint(["id"], [parent.c.id], name="fk_bak_parent"),
    )

    constraints = [
        next(c for c in table.constraints if isinstance(c, UniqueConstraint)),
        next(c for c in table.constraints if isinstance(c, CheckConstraint)),
        next(c for c in table.constraints if isinstance(c, ForeignKeyConstraint)),
    ]
    type_by_class = {
        "UniqueConstraint": "unique_constraint",
        "CheckConstraint": "check_constraint",
        "ForeignKeyConstraint": "foreign_key_constraint",
    }
    for constraint in constraints:
        type_ = type_by_class[type(constraint).__name__]
        assert _included(constraint, constraint.name, type_) is False


def test_constraints_on_normal_table_are_included() -> None:
    table = Table(
        "orders",
        MetaData(),
        Column("id", Integer),
        UniqueConstraint("id", name="uq_orders_id"),
        CheckConstraint("id > 0", name="ck_orders_id"),
    )
    unique = next(c for c in table.constraints if isinstance(c, UniqueConstraint))
    check = next(c for c in table.constraints if isinstance(c, CheckConstraint))
    assert _included(unique, unique.name, "unique_constraint") is True
    assert _included(check, check.name, "check_constraint") is True


def test_columns_follow_their_table() -> None:
    bak = _table(BAK_TABLE)
    normal = _table("margin_north_daily")
    assert _included(bak.c.id, "id", "column") is False
    assert _included(normal.c.id, "id", "column") is True


def test_unbound_column_and_other_object_types_are_kept() -> None:
    # 拿不到父表就按「不豁免」处理：规则只排明确属于备份表的东西。
    assert _included(Column("loose", Integer), "loose", "column") is True
    assert _included(object(), "whatever", "schema") is True


# ---- env.py 接线 -------------------------------------------------------


def test_env_passes_include_object_to_every_context_configure() -> None:
    """autogenerate 与 check 都走 `context.configure`，两处都必须挂上过滤器。"""
    tree = ast.parse(ENV_PY.read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "configure"
    ]
    assert len(calls) == 2, f"env.py 里 context.configure 的调用数变了：{len(calls)}"

    for call in calls:
        kwargs = {kw.arg: kw.value for kw in call.keywords}
        assert "include_object" in kwargs, f"env.py 第 {call.lineno} 行的 context.configure 没挂 include_object"
        value = kwargs["include_object"]
        assert isinstance(value, ast.Name) and value.id == "autogenerate_include_object", (
            f"env.py 第 {call.lineno} 行的 include_object 不是 autogenerate_include_object"
        )
