"""盘中全市场选股扫描的命中事实表 `screen_live_hit`（S1，live-market-screen §5.1）。

一天一行一只（PK `(trade_date, pattern, code)`）：同日同票重复命中走
`ON CONFLICT DO UPDATE`，`hit_count` 递增、`max_*` 取大、`first_seen_at` 不动。
`event_published_at IS NULL` 是事件补发依据（先落表、再发事件、发成功回写）。

索引 `(trade_date, pattern, first_seen_at DESC)` 服务「最近一批命中最先看到谁」
和按日回放；保留期 30 天由 S2 的清理任务负责。

Revision ID: 20261285_screen_live_hit
Revises: 20261284_room_message_dedupe
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261285_screen_live_hit"
down_revision = "20261284_room_message_dedupe"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "screen_live_hit",
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("pattern", sa.Text(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("price", sa.Numeric(10, 3), nullable=False),
        sa.Column("change_pct", sa.Numeric(7, 4), nullable=True),
        sa.Column("volume_ratio", sa.Numeric(7, 4), nullable=True),
        sa.Column("volume", sa.BigInteger(), nullable=True),
        sa.Column("amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("box_high", sa.Numeric(10, 3), nullable=False),
        sa.Column("box_low", sa.Numeric(10, 3), nullable=True),
        sa.Column("box_amp", sa.Numeric(7, 4), nullable=True),
        sa.Column("break_pct", sa.Numeric(7, 4), nullable=True),
        sa.Column(
            "is_st",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "hit_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column("max_break_pct", sa.Numeric(7, 4), nullable=True),
        sa.Column("max_volume_ratio", sa.Numeric(7, 4), nullable=True),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("event_published_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint(
            "trade_date", "pattern", "code", name="pk_screen_live_hit"
        ),
    )
    op.create_index(
        "ix_screen_live_hit_board",
        "screen_live_hit",
        ["trade_date", "pattern", sa.text("first_seen_at DESC")],
    )


def downgrade() -> None:
    op.drop_index("ix_screen_live_hit_board", table_name="screen_live_hit")
    op.drop_table("screen_live_hit")
