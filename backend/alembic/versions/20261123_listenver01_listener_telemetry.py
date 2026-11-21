"""bridge_channel: listener 自报版本与能力

Revision ID: 20261123_listenver01
Revises: 20261123_dmattach01
Create Date: 2026-11-23

心跳顺带带上 `version` 与 `capabilities`，服务端落在通道行上。用户在前端「我的 agent」
就能看到「跑的是哪一版、比服务器旧多少、缺哪些功能」，不必登机器翻日志。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261123_listenver01"
down_revision = "20261123_dmattach01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bridge_channel", sa.Column("listener_version", sa.Text(), nullable=True))
    op.add_column(
        "bridge_channel",
        sa.Column("capabilities", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("bridge_channel", "capabilities")
    op.drop_column("bridge_channel", "listener_version")
