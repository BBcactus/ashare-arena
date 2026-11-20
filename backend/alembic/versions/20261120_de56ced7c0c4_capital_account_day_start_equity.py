"""capital account day start equity

mandate 单日亏损口径（`docs/risk-control.md` §三）需要「当日基准权益」：
加两列，可空——历史行不回填，由调度器 09:20 或首次买入惰性补齐。

Revision ID: de56ced7c0c4
Revises: b7c1d2e3f4a5
Create Date: 2026-11-20 19:20:41.757836

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = 'de56ced7c0c4'
down_revision: str | None = 'b7c1d2e3f4a5'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'capital_account',
        sa.Column('day_start_equity', sa.Numeric(precision=18, scale=2), nullable=True),
    )
    op.add_column('capital_account', sa.Column('day_start_date', sa.Date(), nullable=True))
    # 注意：不要删 ix_securities_pinyin / ix_securities_initials / ix_sector_meta_initials。
    # 它们是裸 SQL 建的 text_pattern_ops 索引（不在 ORM 上），autogenerate 每次都会误报 drop_index。


def downgrade() -> None:
    op.drop_column('capital_account', 'day_start_date')
    op.drop_column('capital_account', 'day_start_equity')
