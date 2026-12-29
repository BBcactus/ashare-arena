"""逐 Agent 的 ACP 自定义模型选择（独立于会话记录/session id）。

- `agent_model_selection`：每 agent 一行，保存 owner 选择值 + 最近一次 listener
  握手观测到的 `configOptions` 与「是否观测到」标记；
- 不改 `agent_conversation.cli_sessions` 或会话号：切换模型只作用于后续轮次，
  同一 Arena 对话历史与 ACP 会话上下文延续。

Revision ID: 20261305_agent_model_selection
Revises: 20261304_chat_queue_priority
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261305_agent_model_selection"
down_revision = "20261304_chat_queue_priority"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_model_selection",
        sa.Column("agent_id", sa.Uuid(), primary_key=True),
        sa.Column("selected_value", sa.Text(), nullable=True),
        sa.Column(
            "config_options",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "config_options_observed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "observed_transport",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "observed_cli",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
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
    )


def downgrade() -> None:
    op.drop_table("agent_model_selection")
