"""会话摘要水位与摘要条目（`docs/design/agent-proactive-memory.md` §8）。

主动记忆第二片需要「每条会话线摘要到哪了」和「哪些区间已生成」两件事，才能做到
失败可重试、重启不重跑、乱序不覆盖。它们**不是记忆表**：摘要正文仍写
`agent_memory_file`（`memory/session/**`），这两张表只存任务状态与索引：

- `agent_session_digest`：每 `(agent_id, line)` 一行，`line=''` 是私聊主线，
  `room:<id>` 是某个群聊；存水位 `last_seq`、待办上界 `pending_to_seq`、状态/租约/重试。
- `agent_session_digest_item`：一个消息区间一行，`dedupe_key` 唯一保证重投幂等；
  新摘要覆盖时旧行标 `superseded`，不删除历史（便于 Admin 看被替代的摘要）。

两表都能空表创建、无回填；降级直接删表（摘要是可重建的派生材料）。

Revision ID: 20261300_session_digest
Revises: 20261299_quiet_backlog
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261300_session_digest"
down_revision = "20261299_quiet_backlog"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_session_digest",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("line", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("room_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "visibility", sa.Text(), nullable=False, server_default=sa.text("'private'")
        ),
        sa.Column("last_seq", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("pending_to_seq", sa.Integer(), nullable=True),
        sa.Column("state", sa.Text(), nullable=False, server_default=sa.text("'idle'")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_digest_path", sa.Text(), nullable=True),
        sa.Column("last_digest_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_dedupe_key", sa.Text(), nullable=True),
        sa.Column(
            "skipped_count", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "failure_count", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "superseded_count", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("agent_id", "line", name="uq_agent_session_digest_agent_line"),
    )
    op.create_index(
        "ix_agent_session_digest_due",
        "agent_session_digest",
        ["state", "next_attempt_at"],
    )
    op.create_table(
        "agent_session_digest_item",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("line", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("room_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "visibility", sa.Text(), nullable=False, server_default=sa.text("'private'")
        ),
        sa.Column("start_seq", sa.Integer(), nullable=False),
        sa.Column("end_seq", sa.Integer(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column(
            "generator", sa.Text(), nullable=False, server_default=sa.text("'structural'")
        ),
        sa.Column("dedupe_key", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "dedupe_key", name="uq_agent_session_digest_item_dedupe"
        ),
    )
    op.create_index(
        "ix_agent_session_digest_item_line",
        "agent_session_digest_item",
        ["agent_id", "line", sa.text("end_seq DESC")],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_agent_session_digest_item_line", table_name="agent_session_digest_item"
    )
    op.drop_table("agent_session_digest_item")
    op.drop_index(
        "ix_agent_session_digest_due", table_name="agent_session_digest"
    )
    op.drop_table("agent_session_digest")
