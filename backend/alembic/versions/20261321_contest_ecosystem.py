"""养蛊生态快照（Phase 4）。

每场赛事每个 active entry 每个评估日一行生态快照：相对排名、风险调整分、
收益 / 回撤 / 波动、成交笔数、pool（main/incubation）、tier（core/standard/
probation/relegated/incubation）、建议资源倍率（>=0）、探索配额与原因。
`UNIQUE(contest_id, agent_id, trade_date)` 支持同交易日重复评估幂等 upsert。

只存评估结论，不修改 `capital_account` 真实资金/规则/排名。

Revision ID: 20261321_contest_ecosystem
Revises: 20261320_style_evaluation
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261321_contest_ecosystem"
down_revision = "20261320_style_evaluation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "contest_ecosystem_snapshot",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.Column("contest_id", sa.BigInteger(), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("risk_adjusted_score", sa.Numeric(14, 6), nullable=False),
        sa.Column("return_pct", sa.Numeric(9, 6), nullable=False),
        sa.Column("max_drawdown", sa.Numeric(9, 6), nullable=False),
        sa.Column("volatility", sa.Numeric(12, 6), nullable=False),
        sa.Column("trades_count", sa.Integer(), nullable=False),
        sa.Column("pool", sa.String(16), nullable=False),
        sa.Column("tier", sa.String(16), nullable=False),
        sa.Column("resource_multiplier", sa.Numeric(8, 3), nullable=False),
        sa.Column(
            "exploration_quota",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "reasons",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "metrics",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "config_version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column(
            "algorithm_version",
            sa.String(32),
            nullable=False,
            server_default=sa.text("'ecosystem-v1'"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "resource_multiplier >= 0",
            name="ck_contest_ecosystem_multiplier_nonneg",
        ),
        sa.UniqueConstraint(
            "contest_id",
            "agent_id",
            "trade_date",
            name="uq_contest_ecosystem_day",
        ),
    )
    op.create_index(
        "ix_contest_ecosystem_contest_day",
        "contest_ecosystem_snapshot",
        ["contest_id", "trade_date"],
    )
    op.create_index(
        "ix_contest_ecosystem_agent",
        "contest_ecosystem_snapshot",
        ["agent_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_contest_ecosystem_agent", table_name="contest_ecosystem_snapshot"
    )
    op.drop_index(
        "ix_contest_ecosystem_contest_day", table_name="contest_ecosystem_snapshot"
    )
    op.drop_table("contest_ecosystem_snapshot")
