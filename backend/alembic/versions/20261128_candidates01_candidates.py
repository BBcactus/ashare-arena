"""candidates (龙头候选池)

切片 1：把龙头战法 `server/app/scoring.py` 的「龙头识别打分卡」落到 analysis 域。
每个交易日由 `zt_pool` + `emotion_daily` + `stock_flow` + `stock_theme` + `lhb_stock_stat`
打分一次，覆盖式写入（先删当日再重插），可重算、不累积脏数据。

`dims` 存 9 个维度分（7 维 + flow + lhb），`reasons` 存可读理由；`engine_version`
让每次算法调整可追溯。数值列 `seal_pct`/`turnover` 存**百分数**（5.0 = 5%），
与 marketdata 的小数 ratio 不同，换算只在打分入口做一次。

Revision ID: 20261128_candidates01
Revises: 20261127_taskrun01
Create Date: 2026-11-22 15:25:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261128_candidates01"
down_revision: str | None = "20261127_taskrun01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "candidates",
        sa.Column("trade_date", sa.Date(), primary_key=True),
        sa.Column("code", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("score", sa.Numeric(6, 2), nullable=False),
        sa.Column("board_count", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("sector", sa.Text(), nullable=True),
        sa.Column("sector_zt", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("seal_pct", sa.Numeric(9, 2), nullable=True),
        sa.Column("seal_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("break_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("turnover", sa.Numeric(9, 2), nullable=True),
        sa.Column("float_cap", sa.Numeric(18, 2), nullable=True),
        sa.Column("first_seal", sa.Time(), nullable=True),
        sa.Column("uniboard", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "dims",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "reasons",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("engine_version", sa.Text(), nullable=False),
        sa.Column(
            "ingested_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        # 命名约定 ck_<table>_<name> 自动补前缀，这里只给后缀
        sa.CheckConstraint(
            "role IN ('真龙','空间板','卡位','跟风','补涨','伪龙头','观察')", name="role"
        ),
    )
    op.create_index(
        "ix_candidates_date_score",
        "candidates",
        ["trade_date", sa.text("score DESC")],
    )
    op.create_index("ix_candidates_date_role", "candidates", ["trade_date", "role"])


def downgrade() -> None:
    op.drop_index("ix_candidates_date_role", table_name="candidates")
    op.drop_index("ix_candidates_date_score", table_name="candidates")
    op.drop_table("candidates")
