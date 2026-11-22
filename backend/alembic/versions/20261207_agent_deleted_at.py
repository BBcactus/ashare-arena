"""agent: 软删水位 `deleted_at` + 名字只在活着的行之间唯一

删除 agent 按「有没有历史」分两条路（`docs/architecture.md` §agent 生命周期）：

- 没有历史 → 硬删，`agent` 行物理消失，名字立刻可再用；
- 有历史 → 软删，置 `deleted_at` + `status=disabled`，行为记录原样保留。

所以 `name` 不能再全表唯一：软删的行留着追溯历史，却要继续占着名字的话，删掉的
agent 会让同名重建永远 409。这里把 `uq_agent_name` 换成部分唯一索引
`uq_agent_name_active (name) WHERE deleted_at IS NULL`——唯一性只约束活着的行。

**不回填**存量 `status='disabled'` 的行：管理员手动停用不是删除（`deleted_at IS NULL`），
它们仍应能被显式删除；回填会把「停用」误标成「已删除」。

Revision ID: 20261207_agent_deleted_at
Revises: 20261206_run_heartbeat
Create Date: 2026-11-23 00:20:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261207_agent_deleted_at"
down_revision: str | None = "20261206_run_heartbeat"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute("ALTER TABLE agent DROP CONSTRAINT IF EXISTS uq_agent_name")
    op.execute(
        "CREATE UNIQUE INDEX uq_agent_name_active ON agent (name) WHERE deleted_at IS NULL"
    )


def downgrade() -> None:
    """回退到全表唯一；若软删行与活着的行重名，回退会失败（需先清理数据）。"""
    op.execute("DROP INDEX IF EXISTS uq_agent_name_active")
    op.create_unique_constraint("uq_agent_name", "agent", ["name"])
    op.drop_column("agent", "deleted_at")
