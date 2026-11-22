"""role / playbook: 分享开关（shared）

`source=agent` 的 Role/Playbook 默认私有（只有创建者和管理员看得到）。作者觉得好用
时可以主动分享：分享后**所有人可见可选用，但仍只有作者能改**——分享只放宽「可见」，
不放宽「可改」（`docs/agent-cycle-and-arena.md` §二）。

独立布尔列而不是 `source` 的第四个值：来源回答「谁造的、能不能改」，分享回答
「给不给别人看」，两个维度正交。预设/用户行本来就公共，`shared` 对它们恒为 false。

Revision ID: 20261208_shared_flag
Revises: 20261206_run_heartbeat
Create Date: 2026-11-23 00:35:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261208_shared_flag"
down_revision: str | None = "20261207_agent_deleted_at"
branch_labels = None
depends_on = None

TABLES = ("role", "playbook")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(
            table,
            sa.Column("shared", sa.Boolean(), nullable=False, server_default=sa.false()),
        )


def downgrade() -> None:
    for table in TABLES:
        op.drop_column(table, "shared")
