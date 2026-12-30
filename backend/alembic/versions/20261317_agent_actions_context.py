"""agent 话语动作台账 + 上下文投递账本（全量闭环 Phase 1/2）。

- `agent_utterance_action`：平台从回复中规则抽取的承诺草稿/判断/触发/自我要求。
- `agent_context_delivery`：同一 provider session 内记忆索引/场景记忆的投递版本账本，
  用于续用轮只发变化（新会话或版本变化才重新水合）。

不替代业务表：承诺仍落 `agent_commitment`，纪律仍落 `agent_memory_file`。

Revision ID: 20261317_agent_actions_context
Revises: 20261316_strategy_execution
Create Date: 2026-12-29
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261317_agent_actions_context"
down_revision = "20261316_strategy_execution"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_utterance_action",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("source_message_id", sa.BigInteger(), nullable=True),
        sa.Column("source_kind", sa.Text(), server_default=text("'reply'"), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default=text("'open'"), nullable=False),
        sa.Column("dedup_key", sa.Text(), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("verify_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("converted_kind", sa.Text(), nullable=True),
        sa.Column("converted_id", sa.Text(), nullable=True),
        sa.Column("resolution_note", sa.Text(), nullable=True),
        sa.Column("meta", postgresql.JSONB(), server_default=text("'{}'::jsonb"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("agent_id", "dedup_key", name="uq_agent_utterance_action_dedup"),
    )
    op.create_index(
        "ix_agent_utterance_action_open",
        "agent_utterance_action",
        ["agent_id", "status", "kind", "created_at"],
    )
    op.create_index(
        "ix_agent_utterance_action_message",
        "agent_utterance_action",
        ["agent_id", "source_message_id"],
    )

    op.create_table(
        "agent_context_delivery",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("context_session_id", sa.Text(), nullable=False),
        sa.Column("item_kind", sa.Text(), nullable=False),
        sa.Column("item_key", sa.Text(), nullable=False),
        sa.Column("version_hash", sa.Text(), nullable=False),
        sa.Column("delivered_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "agent_id",
            "context_session_id",
            "item_kind",
            "item_key",
            "version_hash",
            name="uq_agent_context_delivery",
        ),
    )
    op.create_index(
        "ix_agent_context_delivery_agent",
        "agent_context_delivery",
        ["agent_id", "context_session_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_agent_context_delivery_agent", table_name="agent_context_delivery")
    op.drop_table("agent_context_delivery")
    op.drop_index("ix_agent_utterance_action_message", table_name="agent_utterance_action")
    op.drop_index("ix_agent_utterance_action_open", table_name="agent_utterance_action")
    op.drop_table("agent_utterance_action")
