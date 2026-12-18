"""持久化对话队列 `chat_queue_item`（PR #375，契约 §2）。

服务端队列替代仅本机 localStorage 的 outbox：幂等键唯一、状态机可恢复、按 agent
顺序派发；群聊按目标 agent 各自入队。不新增 pause/steer 协议，只承载「排队等
当前轮完成」。

Revision ID: 20261303_chat_queue
Revises: 20261303_run_context_usage
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261303_chat_queue"
down_revision = "20261303_run_context_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chat_queue_item",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False, server_default=sa.text("'dm'")),
        sa.Column("room_id", sa.Integer(), nullable=True),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("client_message_id", sa.Text(), nullable=True),
        sa.Column("chat_message_id", sa.BigInteger(), nullable=True),
        sa.Column("room_message_id", sa.BigInteger(), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "payload",
            JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "attachments",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "queue_mode",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'one-by-one'"),
        ),
        sa.Column(
            "status", sa.Text(), nullable=False, server_default=sa.text("'queued'")
        ),
        sa.Column("batch_id", sa.Text(), nullable=True),
        sa.Column("dispatch_batch_id", sa.Text(), nullable=True),
        sa.Column("event_id", sa.BigInteger(), nullable=True),
        sa.Column("origin", sa.Text(), nullable=False, server_default=sa.text("'human'")),
        sa.Column("trace_id", sa.Text(), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("attempts", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("idempotency_key", name="uq_chat_queue_item_idempotency"),
        sa.CheckConstraint(
            "scope IN ('dm', 'room')", name="ck_chat_queue_scope_valid"
        ),
        sa.CheckConstraint(
            "queue_mode IN ('one-by-one', 'merged')", name="ck_chat_queue_mode_valid"
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'claimed', 'sent', 'failed', 'cancelled')",
            name="ck_chat_queue_status_valid",
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_chat_queue_attempts_non_negative"),
    )
    op.create_index(
        "ix_chat_queue_agent_status_id",
        "chat_queue_item",
        ["agent_id", "status", "id"],
    )
    op.create_index(
        "ix_chat_queue_scope_room_status_id",
        "chat_queue_item",
        ["scope", "room_id", "status", "id"],
    )


def downgrade() -> None:
    op.drop_index("ix_chat_queue_scope_room_status_id", table_name="chat_queue_item")
    op.drop_index("ix_chat_queue_agent_status_id", table_name="chat_queue_item")
    op.drop_table("chat_queue_item")
