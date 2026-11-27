"""sector_flow_tick：盘中逐只资金流快照（item 270）。

`sector-flow-live` 已经在每 5 分钟抓一次全市场 5570 只的 `amount` / `main_net` /
`change_pct`，但只放进程内存、不落库，板块水位（`sector_water`）只能等 15:25 的
`sector_daily` 收盘定格。这张表把每一拍**逐只**落下来：

- 盘中水位从个股级聚合（板块级可以从个股级聚合，反过来不行；动态板块成分每天重算，
  只有原始逐只值才能保持口径可追溯）；
- `sector_water_get` 读路径只查这张表，不再打上游——agent 数量涨上来也不会放大东财压力
  （owner 2026-11-27 明确要求）。

一天约 48 拍 × 5570 只 ≈ 27 万行，保留 5 天（`settings.sector_flow_tick_retention_days`），
每天 16:36 由 `sector-flow-tick-purge` 清理。主键 `(captured_at, code)` 让同一拍的
重跑天然幂等；`(trade_date, captured_at)` 索引服务「取当天最新一拍」。

Revision ID: 20261242_water01
Revises: 20261241_glance01
Create Date: 2026-11-27
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261242_water01"
down_revision: str | None = "20261241_glance01"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "sector_flow_tick",
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("price", sa.Numeric(10, 3), nullable=True),
        sa.Column("change_pct", sa.Numeric(7, 4), nullable=True),
        sa.Column("amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("main_net", sa.Numeric(18, 2), nullable=True),
        sa.Column(
            "ingested_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("captured_at", "code"),
    )
    op.create_index(
        "ix_sector_flow_tick_date_captured",
        "sector_flow_tick",
        ["trade_date", "captured_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_sector_flow_tick_date_captured", table_name="sector_flow_tick")
    op.drop_table("sector_flow_tick")
