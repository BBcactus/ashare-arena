"""run_access

给 `run_record` 补唤醒来源与当次授权（`docs/agent-listener.md` §6 权限分级）：
- `origin`：唤醒来源（`human:{id}` / `agent:{id}` / `scheduler` …），审计可追；
- `access`：当次授权（`full` / `held`），下单前置按它拦「平台自动唤醒开新仓」。

Revision ID: 9236b9ef24ec
Revises: bf4433d1b5a3
Create Date: 2026-11-20 16:39:39.518991

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '9236b9ef24ec'
down_revision: str | None = 'bf4433d1b5a3'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'run_record',
        sa.Column('origin', sa.Text(), server_default=sa.text("''"), nullable=False),
    )
    op.add_column(
        'run_record',
        sa.Column('access', sa.Text(), server_default=sa.text("'held'"), nullable=False),
    )
    # 注意：不要删 ix_securities_pinyin / ix_securities_initials / ix_sector_meta_initials
    # 这三个 text_pattern_ops 索引是裸 SQL 建的、不在 ORM 元数据里，autogenerate 会误判成
    # 「已删除」。拼音搜索靠它们，移除会掉到全表扫描。


def downgrade() -> None:
    op.drop_column('run_record', 'access')
    op.drop_column('run_record', 'origin')
