"""agent_conversation 加 `acp_reuse_enabled`：ACP 会话复用开关（item 202）。

为什么单独一列而不是往 `cli_sessions` JSONB 里塞 `cfg:` 键：`cli_sessions` 的语义是
「键 → 会话号」，listener 会按 `<cli>` / `acp:<cli>` 直接取用；把布尔配置混进同一个
字典，会让「哪些键是会话、哪些是配置」靠命名约定区分，后续清理/迁移容易误删。
配置是每 agent 一个布尔值，单独一列最省心，也便于详情页直接读写。

默认 `true` 保持 item 201 的行为（复用默认开）；关掉不清已存会话，重开还能接上。

Revision ID: 20261231_acpreuse01
Revises: 20261230_skillver01
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261231_acpreuse01"
down_revision = "20261230_skillver01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_conversation",
        sa.Column(
            "acp_reuse_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )


def downgrade() -> None:
    op.drop_column("agent_conversation", "acp_reuse_enabled")
