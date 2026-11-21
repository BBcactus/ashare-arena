"""agent engine binding

Revision ID: 20261121_engine01
Revises: c4d5e6f7a8b9
Create Date: 2026-11-21 16:24:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261121_engine01"
down_revision: str | None = "c4d5e6f7a8b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("agent", sa.Column("engine", sa.Text(), nullable=True))
    op.add_column(
        "agent", sa.Column("engine_bound_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("pairing_code", sa.Column("engine", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("pairing_code", "engine")
    op.drop_column("agent", "engine_bound_at")
    op.drop_column("agent", "engine")
