"""chat rooms (S5)

Revision ID: 20261121_rooms01
Revises: 20261121_engine01
Create Date: 2026-11-21 17:40:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261121_rooms01"
down_revision: str | None = "20261121_engine01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "chat_room",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("owner_user_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        #: `group`（多 agent 群聊）/ `dm`（用户与单个 agent 的私聊占位）
        sa.Column("kind", sa.Text(), server_default=sa.text("'group'"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chat_room")),
    )
    op.create_index(
        "ix_chat_room_owner", "chat_room", ["owner_user_id"], unique=False
    )

    op.create_table(
        "chat_room_member",
        sa.Column("room_id", sa.BigInteger(), nullable=False),
        sa.Column("agent_id", sa.BigInteger(), nullable=False),
        sa.Column("role", sa.Text(), server_default=sa.text("'agent'"), nullable=False),
        sa.Column(
            "joined_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("room_id", "agent_id", name=op.f("pk_chat_room_member")),
    )
    op.create_index(
        "ix_chat_room_member_agent", "chat_room_member", ["agent_id"], unique=False
    )

    op.create_table(
        "chat_room_message",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("room_id", sa.BigInteger(), nullable=False),
        #: `user` / `agent` / `system`：群聊里三方都能说话，人和 agent 用 sender_id 区分
        sa.Column("sender_type", sa.Text(), nullable=False),
        sa.Column("sender_id", sa.BigInteger(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "meta",
            sa.dialects.postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chat_room_message")),
    )
    op.create_index(
        "ix_chat_room_message_room", "chat_room_message", ["room_id", "id"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_chat_room_message_room", table_name="chat_room_message")
    op.drop_table("chat_room_message")
    op.drop_index("ix_chat_room_member_agent", table_name="chat_room_member")
    op.drop_table("chat_room_member")
    op.drop_index("ix_chat_room_owner", table_name="chat_room")
    op.drop_table("chat_room")
