"""agent 附加打法（item 122）

一个 agent 可以绑多套打法，但 **主打法仍然只有一个**：`agent.playbook_id` 不动，
wake / prompt 拼装 / 预设订阅 / 风控继续读它；本表只存「附加参考」的打法 id。

- 复合主键 `(agent_id, playbook_id)` 就是唯一约束，关联行没有自身属性，不另加代理 id；
- 两个外键都 `ON DELETE CASCADE`：删 agent 或删打法时关联行跟着删，不留孤儿；
- `playbook_id` 单列索引给「按打法反查」与级联删除用（复合主键只覆盖 agent_id 前缀）。

**不迁移存量数据**：存量的 `agent.playbook_id` 就是主打法，附加集合初始为空，
语义与迁移前完全一致（老客户端读到的 `additional_playbook_ids` 恒为 `[]`）。

Revision ID: 20261215_agent_playbook_link
Revises: 20261214_role_preset_subs
Create Date: 2026-11-24 02:40:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261215_agent_playbook_link"
down_revision: str | None = "20261214_role_preset_subs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_playbook_link",
        sa.Column("agent_id", sa.BigInteger(), nullable=False),
        sa.Column("playbook_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["agent_id"], ["agent.id"], name="fk_agent_playbook_link_agent", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["playbook_id"],
            ["playbook.id"],
            name="fk_agent_playbook_link_playbook",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("agent_id", "playbook_id", name="pk_agent_playbook_link"),
    )
    op.create_index(
        "ix_agent_playbook_link_playbook", "agent_playbook_link", ["playbook_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_agent_playbook_link_playbook", table_name="agent_playbook_link")
    op.drop_table("agent_playbook_link")
