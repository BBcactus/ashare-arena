"""退役旧角色设定：brief/style/horizon 只保留在工作区种子中。

- 旧角色（已有 ``seed_files`` 且含 ``ROLE.md`` 的角色）在首次绑定时已把 brief/style/horizon
  写入 agent 工作区的 ROLE.md/SOUL.md 等文件，运行时不再注入 role.brief/style/horizon。
  本迁移清理 role 表里的旧字段，避免其它入口再把它们当成权威配置。
- 存量 ``template_key`` 按 ``evaluation_contract.mode`` 回填（apprentice/self_created/hybrid），
  与 Phase 2 的角色卡模板分类对齐。
- 种子内容仍保留在 ``role.seed_files`` 与各 agent 的工作区文件中，可继续用于新建 agent 的
  初始种子；本迁移不修改 seed_files。

Revision ID: 20261323_retire_role_brief
Revises: 20261322_ab_experiments
Create Date: 2026-12-31
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261323_retire_role_brief"
down_revision = "20261322_ab_experiments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    # 1) template_key 按评估契约模式回填（仅空值；已有模板 key 不覆盖）
    bind.execute(
        sa.text(
            """
            UPDATE role
               SET template_key = evaluation_contract ->> 'mode'
             WHERE (template_key IS NULL OR template_key = '')
               AND evaluation_contract ->> 'mode' IN ('apprentice', 'self_created', 'hybrid')
            """
        )
    )
    # 2) 已有 ROLE.md 种子的旧角色，退役运行时旧设定字段
    bind.execute(
        sa.text(
            """
            UPDATE role
               SET brief = NULL,
                   style = NULL,
                   horizon = NULL
             WHERE seed_files IS NOT NULL
               AND seed_files ? 'ROLE.md'
               AND seed_version IS NOT NULL
            """
        )
    )


def downgrade() -> None:
    # 旧字段内容已迁入 seed_files / 工作区种子，清空动作不自动回填（保留审计可追溯的种子）。
    pass
