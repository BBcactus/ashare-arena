"""playbook: 归属用户 + 可见性（private / public）

打法从「agent 私有」改为「用户私有」，语义与 `role` 完全对齐：同一用户名下的
所有 agent 都能选用，换用户登录看不到私有打法；`visibility=public` 时其他登录
用户只读可选。

回填规则（agent → user 反推，与 `20261123_role_owner` 同口径）；
接在 `20261211_candidates_ratio` 之后，避免与并行分支各留一个 head：
1. `agent_id` 能对到 `agent.owner_user_id` 的行 → `user_id = owner_user_id`；
2. 旧 `shared=true` 的行 → `visibility='public'`（旧分享语义 = 公开可见）；
3. **反推不到归属**的 `source='agent'` 行（agent 已删 / owner 为空）→ `user_id` 留 NULL
   且保持 `private`：升级前它们只对生成它的 agent 可见，生成者不存在后无人能证明
   它该公开，因此只有管理员可见（与 role 迁移一致，不悄悄放大可见范围）；
4. 预设（`source='preset'`）与历史 `source='user'` 行 → `user_id` 保持 NULL：
   两者都是公共基线，靠 source 规则可见，不依赖 `visibility`。

判定口径：`user_id IS NULL` = 公共基线（preset / 历史 user 行）或无主的 agent 行，
具体可见性由 `source` + `visibility` 共同决定，见 `is_visible_to_user`
（`backend/app/strategy/domain/models.py`）。

Revision ID: 20261124_playbook_owner
Revises: 20261211_candidates_ratio
Create Date: 2026-11-23 22:15:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "20261124_playbook_owner"
down_revision: str | None = "20261211_candidates_ratio"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("playbook", sa.Column("user_id", sa.Integer(), nullable=True))
    op.add_column(
        "playbook",
        sa.Column(
            "visibility",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'private'"),
        ),
    )
    op.create_index("ix_playbook_user", "playbook", ["user_id"])

    # 1) 已有 agent 打法 → 反推归属用户。
    op.execute(
        """
        UPDATE playbook AS p
        SET user_id = a.owner_user_id
        FROM agent AS a
        WHERE p.agent_id = a.id
          AND p.user_id IS NULL
          AND a.owner_user_id IS NOT NULL
        """
    )
    # 2) 旧的「分享」语义 = 公开可见。
    op.execute("UPDATE playbook SET visibility = 'public' WHERE shared = true")


def downgrade() -> None:
    # 可见性可逆回去：public 还原为 shared=true，private 还原为 false。
    op.execute("UPDATE playbook SET shared = (visibility = 'public')")
    op.drop_index("ix_playbook_user", table_name="playbook")
    op.drop_column("playbook", "visibility")
    op.drop_column("playbook", "user_id")
