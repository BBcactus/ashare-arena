"""role: 归属用户 + 可见性（private / public）

角色从「agent 私有」改为「用户私有」：同一用户名下的所有 agent 都能选用，
换用户登录看不到私有角色。已有 `source=agent` 的行由 `agent.owner_user_id`
反推 `user_id`；旧的 `shared=true` 映射为 `visibility='public'`。

Revision ID: 20261123_role_owner
Revises: 20261210_sprint_pool
Create Date: 2026-11-23 21:55:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261123_role_owner"
down_revision: str | None = "20261210_sprint_pool"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("role", sa.Column("user_id", sa.Integer(), nullable=True))
    op.add_column(
        "role",
        sa.Column(
            "visibility",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'private'"),
        ),
    )
    op.create_index("ix_role_user", "role", ["user_id"])

    # 已有 agent 角色 → 反推归属用户；agent 已删/无 owner 的行保持 NULL（仅管理员可见）。
    op.execute(
        """
        UPDATE role AS r
        SET user_id = a.owner_user_id
        FROM agent AS a
        WHERE r.agent_id = a.id
          AND r.user_id IS NULL
          AND a.owner_user_id IS NOT NULL
        """
    )
    # 旧的「分享」语义 = 公开可见。
    op.execute("UPDATE role SET visibility = 'public' WHERE shared = true")


def downgrade() -> None:
    # 可见性可逆回去：public 还原为 shared=true，private 还原为 false。
    op.execute("UPDATE role SET shared = (visibility = 'public')")
    op.drop_index("ix_role_user", table_name="role")
    op.drop_column("role", "visibility")
    op.drop_column("role", "user_id")
