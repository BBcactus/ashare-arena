"""agent conversation cli sessions

给每个 agent 的对话容器加一列 `cli_sessions`（`{cli_name: session_id}`），
让 listener 下一轮能用 `--resume` 续用 CLI 会话，不必重灌上下文
（`docs/agent-chat-latency.md` 优化项 C）。

Revision ID: c4d5e6f7a8b9
Revises: 082eb07fb82b
Create Date: 2026-11-21 01:22:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = 'c4d5e6f7a8b9'
down_revision: str | None = '082eb07fb82b'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'agent_conversation',
        sa.Column(
            'cli_sessions',
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column('agent_conversation', 'cli_sessions')