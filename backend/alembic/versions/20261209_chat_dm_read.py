"""chat_dm_read: DM 已读游标

群聊的已读游标放在 `chat_room.owner_last_read_seq`（用户恒为房主），单聊没有房间表，
单独建一张 `(principal_id, agent_id)` → `last_read_id` 的游标表。没有记录即「从未读过」，
未读从第一条 agent 消息算起；游标只前进不后退（重复推进幂等）。

Revision ID: 20261209_chat_dm_read
Revises: 20261208_shared_flag
Create Date: 2026-11-23 12:30:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261209_chat_dm_read"
down_revision: str | None = "20261208_shared_flag"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chat_dm_read",
        sa.Column("principal_id", sa.BigInteger(), nullable=False),
        sa.Column("agent_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "last_read_id",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("principal_id", "agent_id"),
    )
    op.create_index("ix_chat_dm_read_agent", "chat_dm_read", ["agent_id"])


def downgrade() -> None:
    op.drop_index("ix_chat_dm_read_agent", table_name="chat_dm_read")
    op.drop_table("chat_dm_read")
