"""autogenerate 过滤器：`*_bak_*` 备份表与声明式分区子表的豁免（item 230 / 2c / 101）。

备份表是**数据**不是 schema：它只存在于开发库，模型里没有，autogenerate 会把它
报成 `remove_table`。分区子表是 `PARTITION OF` 的派生物：列形状跟随父表，metadata
只登记父表。两类豁免规则都必须窄——备份表只认 `_bak_` 中缀，分区子表只认 env.py
从 `pg_inherits` + `pg_class.relispartition` 反射出来的实际清单，不碰任何正常表，
也不掩盖「分区父表未登记」的漂移。
"""
from __future__ import annotations

import ast
import pathlib
from collections.abc import Iterator

import pytest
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
    is_partition_child_table,
    set_partition_child_tables,
)

ENV_PY = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "env.py"

BAK_TABLE = "margin_north_daily_bak_20261124"

PARTITION_CHILD = "fact_indicator_daily_2026"
PARTITION_PARENT = "fact_indicator_daily"


@pytest.fixture(autouse=True)
def _reset_partition_filter() -> Iterator[None]:
    """分区子表清单是进程级注入的，用例结束后复位，避免泄漏到其它用例。"""
    yield
    set_partition_child_tables(())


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


# ---- 分区子表（item 101） ----------------------------------------------


def test_partition_child_is_exempt_only_after_registration() -> None:
    """未注入清单时照常参与 diff（父表漏登记时子表不能替它挡枪）。"""
    table = _table(PARTITION_CHILD)
    assert _included(table, PARTITION_CHILD, "table") is True

    set_partition_child_tables([PARTITION_CHILD])
    assert is_partition_child_table(PARTITION_CHILD)
    assert _included(table, PARTITION_CHILD, "table") is False
    # 子对象跟着父表一起豁免（分区索引如 `*_pkey` 也挂在子表上）。
    assert _included(table.c.id, "id", "column") is False
    index = Index(f"ix_{PARTITION_CHILD}_id", table.c.id)
    assert _included(index, index.name, "index") is False


def test_partition_filter_does_not_hide_unregistered_parent() -> None:
    """只跳子表：父表不在 metadata 时仍然是 remove_table 漂移。"""
    set_partition_child_tables([PARTITION_CHILD])
    assert _included(_table(PARTITION_CHILD), PARTITION_CHILD, "table") is False
    assert _included(_table(PARTITION_PARENT), PARTITION_PARENT, "table") is True


def test_partition_filter_depends_on_reflected_names_not_prefixes() -> None:
    """同名前缀但没被库反射为分区的表不豁免（不能按名字一刀切）。"""
    set_partition_child_tables([PARTITION_CHILD])
    lookalike = "fact_indicator_daily_2028"
    assert is_partition_child_table(lookalike) is False
    assert _included(_table(lookalike), lookalike, "table") is True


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


def test_env_reflects_partition_children_from_catalog() -> None:
    """分区子表清单必须来自库（pg_inherits + relispartition），不是静态名字表。"""
    source = ENV_PY.read_text(encoding="utf-8")
    assert "set_partition_child_tables" in source
    assert "pg_inherits" in source
    assert "relispartition" in source
