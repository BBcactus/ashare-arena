"""agent_record (单场战绩)

Revision ID: 20261124_record01
Revises: 20261124_payout01
Create Date: 2026-11-24 10:30:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261124_record01"
down_revision: str | None = "20261124_payout01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "agent_record",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("agent_id", sa.BigInteger(), nullable=False),
        sa.Column("contest_id", sa.BigInteger(), nullable=False),
        sa.Column("return_pct", sa.Numeric(7, 4), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        # 单场只写 0/1，跨场聚合 = AVG
        sa.Column("win_rate", sa.Numeric(5, 4), nullable=False),
        sa.Column("bust_rate", sa.Numeric(5, 4), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("contest_id", "agent_id", name="uq_agent_record_contest_agent"),
    )
    op.create_index("ix_agent_record_agent", "agent_record", ["agent_id"])


def downgrade() -> None:
    op.drop_index("ix_agent_record_agent", table_name="agent_record")
    op.drop_table("agent_record")
