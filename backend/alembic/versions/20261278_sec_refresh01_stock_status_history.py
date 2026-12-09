"""sec_refresh01: `dim_stock_status_history`（历史 ST 状态区间，选股 S1）

为什么现在建：选股的「非 ST / 是否 ST」按交易日点查必须 PIT 正确。`securities.is_st`
只是当前值，回测/历史日期直接读它会把今天的 ST 状态套到昨天。本表按区间存
`[start_date, end_date]`（两端都含，点查用设计 §4.3 的 `BETWEEN`）内的 `is_st`，
无区间时查询回落当前值并标 gap。

写入侧（`SyncStockStatusHistory`）保证：
- 状态或名称任一变化：先把旧开放区间 `end_date` 关到上一交易日，再插入新区间；
- 同一观测日重复观测（08:30 ST-only + 15:06 全量）原地纠正，不产生两行；
- 首次观测从部署日起插一条 `source='bootstrap'`，不把当前状态回溯到上市日。

迁移 id 22 字符（≤32，`alembic_version.version_num` 是 varchar(32)）。
`ux_status_history_open` 是部分唯一索引：每只票最多一个 `end_date IS NULL` 的开放区间，
这是点查防重最便宜的手段（不用 btree_gist）。

Revision ID: 20261278_sec_refresh01
Revises: 20261277_lhb_drop_selfcheck
Create Date: 2026-12-09 14:45:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "20261278_sec_refresh01"
down_revision: str | None = "20261277_lhb_drop_selfcheck"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dim_stock_status_history",
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("is_st", sa.Boolean(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "ingested_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "end_date IS NULL OR end_date >= start_date",
            name="ck_dim_stock_status_history_status_history_range",
        ),
        sa.PrimaryKeyConstraint("code", "start_date", name="pk_dim_stock_status_history"),
    )
    op.create_index(
        "ux_status_history_open",
        "dim_stock_status_history",
        ["code"],
        unique=True,
        postgresql_where=sa.text("end_date IS NULL"),
    )
    op.create_index(
        "ix_status_history_code_range",
        "dim_stock_status_history",
        ["code", "start_date", "end_date"],
    )


def downgrade() -> None:
    op.drop_index("ix_status_history_code_range", table_name="dim_stock_status_history")
    op.drop_index("ux_status_history_open", table_name="dim_stock_status_history")
    op.drop_table("dim_stock_status_history")
