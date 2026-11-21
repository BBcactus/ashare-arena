"""单聊附件（dm_attachment）

Revision ID: 20261123_dmattach01
Revises: 20261122_acctmgmt01
Create Date: 2026-11-23 10:00:00.000000

单聊（DM）也有附件：与房间附件同构的两步式——先 `POST /chat/{agent_id}/attachments`
落盘拿 `storage_key`，发消息时带 `attachments=[{storage_key,name,size_bytes,mime}]`，
落 `dm_attachment` 关联到 `chat_message`。下载走 `GET /chat/attachments/{id}`。
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261123_dmattach01"
down_revision: str | None = "20261122_acctmgmt01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "dm_attachment",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("mime", sa.Text(), nullable=False),
        sa.Column("storage_key", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_dm_attachment_message", "dm_attachment", ["message_id"])


def downgrade() -> None:
    op.drop_index("ix_dm_attachment_message", table_name="dm_attachment")
    op.drop_table("dm_attachment")
