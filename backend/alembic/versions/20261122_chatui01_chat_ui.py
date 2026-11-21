"""chat ui（三栏会话 / 未读 / 引用 / 撤回 / 附件）

Revision ID: 20261122_chatui01
Revises: 20261121_rooms01
Create Date: 2026-11-22 10:00:00.000000

对应 `docs/chat-ui.md` §5：
- `chat_room` 加「最后消息摘要 / 已读游标 / 软删」四列，列表排序与未读靠它；
- `chat_room_message` 加「引用 / 提及 / 撤回」三列；
- 新表 `chat_room_attachment`（P2 附件用，表和契约一次落好）。
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261122_chatui01"
down_revision: str | None = "20261121_settle01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # -- chat_room：列表排序 + 未读 + 软删 ------------------------------------
    op.add_column("chat_room", sa.Column("last_message_at", sa.DateTime(timezone=True)))
    op.add_column("chat_room", sa.Column("last_message_preview", sa.Text()))
    op.add_column(
        "chat_room",
        sa.Column(
            "owner_last_read_seq",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column("chat_room", sa.Column("archived_at", sa.DateTime(timezone=True)))
    op.create_index(
        "ix_chat_room_owner_last_message",
        "chat_room",
        ["owner_user_id", sa.text("last_message_at DESC NULLS LAST")],
    )

    # -- chat_room_message：引用 / 提及 / 撤回 -------------------------------
    op.add_column("chat_room_message", sa.Column("reply_to_id", sa.BigInteger()))
    op.add_column(
        "chat_room_message",
        sa.Column(
            "mentions",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column("chat_room_message", sa.Column("recalled_at", sa.DateTime(timezone=True)))

    # -- chat_room_attachment：P2 附件 --------------------------------------
    op.create_table(
        "chat_room_attachment",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        #: `image` / `file`
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("mime", sa.Text(), nullable=False),
        #: 落盘相对路径（不对外暴露，下载走鉴权路由）
        sa.Column("storage_key", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chat_room_attachment")),
    )
    op.create_index(
        "ix_chat_room_attachment_message",
        "chat_room_attachment",
        ["message_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_chat_room_attachment_message", table_name="chat_room_attachment")
    op.drop_table("chat_room_attachment")

    op.drop_column("chat_room_message", "recalled_at")
    op.drop_column("chat_room_message", "mentions")
    op.drop_column("chat_room_message", "reply_to_id")

    op.drop_index("ix_chat_room_owner_last_message", table_name="chat_room")
    op.drop_column("chat_room", "archived_at")
    op.drop_column("chat_room", "owner_last_read_seq")
    op.drop_column("chat_room", "last_message_preview")
    op.drop_column("chat_room", "last_message_at")
