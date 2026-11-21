"""contest settled_at (结算幂等锚点)

Revision ID: 20261121_settle01
Revises: 20261121_rooms01
Create Date: 2026-11-21 18:35:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261121_settle01"
down_revision: str | None = "20261121_rooms01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 非空 = 已结算；SettleContest 看到它就直接短路，避免重复发奖。
    op.add_column(
        "contest",
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("contest", "settled_at")
