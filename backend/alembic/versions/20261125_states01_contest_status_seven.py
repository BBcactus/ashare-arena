"""contest 七态：历史 pending -> applying

Revision ID: 20261125_states01
Revises: 20261124_acctperm01
Create Date: 2026-11-25
"""

from collections.abc import Sequence

from alembic import op

revision: str = "20261125_states01"
down_revision: str | Sequence[str] | None = "20261124_acctperm01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 旧语义 pending 表示「未开赛」，新状态机里对应 applying（报名中）。
    op.execute("UPDATE contest SET status = 'applying' WHERE status = 'pending'")


def downgrade() -> None:
    op.execute("UPDATE contest SET status = 'pending' WHERE status = 'applying'")
