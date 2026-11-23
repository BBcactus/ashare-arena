"""sprint_pool: 强势股池定格（15:05 后当日榜可回溯）

`/market/sprint-pool` 16:39 仍返回 `is_final=false`（标「盘中快照」），根因是强势股池
**只在上游即取即用、从不落库**：盘后再打一次上游，被限流时就是空，页面也分不清
「今天没票」和「没取到」。

落一份定格行之后，盘后（>= 15:05）一律读库：`is_final=true`、可回溯、可对账。
上游 `getTopicQSPool` 只认当日，所以这张表每天一份、按 `(code, trade_date)` 幂等 upsert。

Revision ID: 20261210_sprint_pool
Revises: 20261209_chat_dm_read
Create Date: 2026-11-23 17:20:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261210_sprint_pool"
down_revision: str | None = "20261209_chat_dm_read"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sprint_pool",
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("price", sa.Numeric(precision=10, scale=3), nullable=True),
        sa.Column("change_pct", sa.Numeric(precision=7, scale=4), nullable=True),
        sa.Column("turnover_pct", sa.Numeric(precision=7, scale=4), nullable=True),
        sa.Column("sector", sa.Text(), nullable=True),
        sa.Column("source", sa.Text(), server_default=sa.text("'eastmoney'"), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "ingested_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("code", "trade_date"),
    )
    op.create_index("ix_sprint_pool_trade_date", "sprint_pool", ["trade_date"])


def downgrade() -> None:
    op.drop_index("ix_sprint_pool_trade_date", table_name="sprint_pool")
    op.drop_table("sprint_pool")
