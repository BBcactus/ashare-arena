"""oms_ledger.dedupe_key (资金流水幂等键)

Revision ID: 20261124_payout01
Revises: 20261123_listenver01
Create Date: 2026-11-24 10:00:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261124_payout01"
down_revision: str | None = "20261123_listenver01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 非空 = 该笔资金进出有业务幂等键（如 contest:1:prize:2），同键只允许落一笔。
    op.add_column("oms_ledger", sa.Column("dedupe_key", sa.Text(), nullable=True))
    op.create_index(
        "uq_oms_ledger_dedupe",
        "oms_ledger",
        ["dedupe_key"],
        unique=True,
        postgresql_where=sa.text("dedupe_key IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_oms_ledger_dedupe", table_name="oms_ledger")
    op.drop_column("oms_ledger", "dedupe_key")
