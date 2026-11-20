"""oms order expired_at（收盘废单）

Revision ID: a1f2c3d4e5b6
Revises: 0c681047121d
Create Date: 2026-11-20 23:05:00.000000

A 股委托当日有效：收盘后未成交部分由日终作业自动作废（status=expired），
`expired_at` 记作废时间，与用户主动撤单的 `cancelled_at` 分开。
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = 'a1f2c3d4e5b6'
down_revision: str | None = '0c681047121d'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'oms_order',
        sa.Column('expired_at', sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('oms_order', 'expired_at')
