"""bridge_channel 加 `skill_version`：本机技能包版本（item 199）。

为什么落在通道行而不是 agent 表：技能包是**执行端的安装产物**，同一 agent 换机器 /
重装 listener 都会变；通道行本来就是 listener 每 30 秒刷新一次的可观测快照
（`listener_version` / `capabilities` 已在这里），再加一个字段不需要新表。

Revision ID: 20261230_skillver01
Revises: 20261229_agent_task
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261230_skillver01"
down_revision = "20261229_agent_task"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bridge_channel", sa.Column("skill_version", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("bridge_channel", "skill_version")
