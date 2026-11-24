"""margin_north_daily → margin_trade_daily：两融表瘦身改名

item 148（owner 2026-11-24）：这张表从来只装得下融资/融券余额三项，北向三列
（`margin_stock_count` / `north_deal_amount` / `north_quota_balance`）结构性不可得——
北向净买入 2024-08 起停发、额度余额不再披露、两融标的数不在 `RPTA_RZRQ_LSHJ` 返回里。
继续挂着北向名字只会让读表的人以为这里有北向数据，所以：

1. `ALTER TABLE ... RENAME TO margin_trade_daily`（保住 11-06 起的存量行，不 drop 重建）；
2. 主键约束跟着改名（`pk_margin_north_daily` → `pk_margin_trade_daily`，PG 会连带重命名索引）；
3. 删掉三列（删前实测：10 行里 north_deal_amount/north_quota_balance 各 9 行非空、
   margin_stock_count 8 行非空，全部来自 11-19 一次性 bootstrap 的旧 importer，单位「亿元」，
   与现契约「元」不一致、口径不可追溯；日更生产者写入的行三列全 NULL）。

downgrade 把三列按原类型加回（可空，不回填数据），再改回旧表名——列里的历史值无法恢复，
这是删列的固有代价，换取的是表名与内容一致。

Revision ID: 20261217_margin_trade_daily
Revises: 20261216_owner_agenda_body
Create Date: 2026-11-24 09:40:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261217_margin_trade_daily"
down_revision: str | None = "20261216_owner_agenda_body"
branch_labels = None
depends_on = None

_OLD = "margin_north_daily"
_NEW = "margin_trade_daily"
_OLD_PK = "pk_margin_north_daily"
_NEW_PK = "pk_margin_trade_daily"
_DROPPED_COLUMNS = ("margin_stock_count", "north_deal_amount", "north_quota_balance")


def _offline() -> bool:
    """`alembic upgrade --sql` 没有可反省的连接，只能按规范前态直出语句。"""
    return bool(op.get_context().as_sql)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {col["name"] for col in sa.inspect(op.get_bind()).get_columns(table)}


def _pk_name(table: str) -> str | None:
    return sa.inspect(op.get_bind()).get_pk_constraint(table).get("name")


def _rename_pk(table: str, old: str, new: str) -> None:
    """改主键约束名；约束名已是 new 或不是 old 时跳过（幂等）。"""
    if _pk_name(table) != old:
        return
    op.execute(f'ALTER TABLE "{table}" RENAME CONSTRAINT "{old}" TO "{new}"')


def upgrade() -> None:
    if _offline():
        # 离线 SQL 假定规范前态（旧表名 + 旧主键 + 三个北向列），不做事前探测：
        # 语句要能永远生成，幂等判断只在连库执行时做。
        op.rename_table(_OLD, _NEW)
        op.execute(f'ALTER TABLE "{_NEW}" RENAME CONSTRAINT "{_OLD_PK}" TO "{_NEW_PK}"')
        for column in _DROPPED_COLUMNS:
            op.drop_column(_NEW, column)
        return
    tables = _tables()
    if _OLD in tables and _NEW not in tables:
        op.rename_table(_OLD, _NEW)
    if _NEW not in _tables():
        return
    _rename_pk(_NEW, _OLD_PK, _NEW_PK)
    columns = _columns(_NEW)
    for column in _DROPPED_COLUMNS:
        if column in columns:
            op.drop_column(_NEW, column)


def downgrade() -> None:
    if _offline():
        for column, type_ in (
            ("margin_stock_count", sa.Integer()),
            ("north_deal_amount", sa.Numeric(18, 2)),
            ("north_quota_balance", sa.Numeric(18, 2)),
        ):
            op.add_column(_NEW, sa.Column(column, type_, nullable=True))
        op.execute(f'ALTER TABLE "{_NEW}" RENAME CONSTRAINT "{_NEW_PK}" TO "{_OLD_PK}"')
        op.rename_table(_NEW, _OLD)
        return
    tables = _tables()
    if _NEW not in tables:
        return
    columns = _columns(_NEW)
    if "margin_stock_count" not in columns:
        op.add_column(_NEW, sa.Column("margin_stock_count", sa.Integer(), nullable=True))
    if "north_deal_amount" not in columns:
        op.add_column(
            _NEW, sa.Column("north_deal_amount", sa.Numeric(18, 2), nullable=True)
        )
    if "north_quota_balance" not in columns:
        op.add_column(
            _NEW, sa.Column("north_quota_balance", sa.Numeric(18, 2), nullable=True)
        )
    _rename_pk(_NEW, _NEW_PK, _OLD_PK)
    if _NEW in _tables() and _OLD not in _tables():
        op.rename_table(_NEW, _OLD)
