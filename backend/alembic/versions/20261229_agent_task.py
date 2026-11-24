"""agent 任务板（item 111 / S5）

新建 `agent_task`：带地址（from/to）、状态机、depth（写入时算死）、回执字段
（decline_reason/result）与父子链。索引按三条真实查询建：

- 收件箱：`(to_agent_id, status, created_at)` —— task_list box=received + 配额 count_in；
- 发件箱：`(from_agent_id, created_at)` —— task_list box=sent + 配额 count_out；
- 派生链追溯：`parent_task_id`。

Revision ID: 20261229_agent_task
Revises: 20261229_room_digest_window
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261229_agent_task"
down_revision = "20261229_room_digest_window"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_task",
        sa.Column("id", sa.BigInteger(), autoincrement=True, primary_key=True),
        sa.Column("from_agent_id", sa.BigInteger(), nullable=False),
        sa.Column("to_agent_id", sa.BigInteger(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("brief", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "status", sa.Text(), nullable=False, server_default=sa.text("'pending'")
        ),
        sa.Column("depth", sa.SmallInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("parent_task_id", sa.BigInteger(), nullable=True),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decline_reason", sa.Text(), nullable=True),
        sa.Column("result", sa.Text(), nullable=True),
        sa.Column("trace_id", sa.Text(), nullable=False, server_default=sa.text("''")),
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
        sa.CheckConstraint(
            "status in ('pending','accepted','declined','done','failed')",
            name="status",
        ),
        sa.CheckConstraint("depth >= 0", name="depth_non_negative"),
        sa.CheckConstraint("from_agent_id <> to_agent_id", name="not_self"),
    )
    op.create_index(
        "ix_agent_task_to_status",
        "agent_task",
        ["to_agent_id", "status", "created_at"],
    )
    op.create_index(
        "ix_agent_task_from_created", "agent_task", ["from_agent_id", "created_at"]
    )
    op.create_index("ix_agent_task_parent", "agent_task", ["parent_task_id"])
    # 存量 agent 的订阅补上派发事件：新建 agent 走 DEFAULT_SUBSCRIPTIONS 自动带上，
    # 但升级前已有的 wake_policy 不会——不补的话「派任务」对老 agent 只落事件、不叫醒。
    # 只加这一条，不动他们已有的订阅；回执事件仍然不默认订阅。
    op.execute(
        """
        UPDATE wake_policy
        SET "on" = "on" || '["agent.task_assigned"]'::jsonb
        WHERE "on" IS NOT NULL
          AND NOT ("on" @> '["agent.task_assigned"]'::jsonb)
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE wake_policy
        SET "on" = "on" - 'agent.task_assigned'
        WHERE "on" @> '["agent.task_assigned"]'::jsonb
        """
    )
    op.drop_index("ix_agent_task_parent", table_name="agent_task")
    op.drop_index("ix_agent_task_from_created", table_name="agent_task")
    op.drop_index("ix_agent_task_to_status", table_name="agent_task")
    op.drop_table("agent_task")
