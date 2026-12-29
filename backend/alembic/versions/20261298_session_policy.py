"""agent_conversation: 会话策略与最近一次换会话原因。

`docs/design/agent-proactive-memory.md` §2.8：会话何时重建从「本机 env + 跨自然日硬编码」
改为按 agent 配置。新增两列：

- `session_policy`：`{mode, idle_minutes, rotate_tokens, handoff_turns}`；默认 `{}`，
  读取时由 listener 的 `parse_policy` 收口成 `continuous`，老行行为不变。
- `session_last_switch`：listener 上报的 `{at, reason, mode, transport, session_id}`，
  只存短原因，供用户端 Agent 管理页与 Admin 上下文页解释「为什么换了会话」。

复用开关仍用已有的 `acp_reuse_enabled`，不迁移、不改语义；两列都可空/有默认，
升降级不依赖回填。

Revision ID: 20261298_session_policy
Revises: 20261297_trading_checks
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261298_session_policy"
down_revision = "20261297_trading_checks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_conversation",
        sa.Column(
            "session_policy",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.add_column(
        "agent_conversation",
        sa.Column(
            "session_last_switch",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("agent_conversation", "session_last_switch")
    op.drop_column("agent_conversation", "session_policy")
