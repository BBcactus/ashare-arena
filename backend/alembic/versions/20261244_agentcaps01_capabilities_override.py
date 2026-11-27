"""agent 加能力覆盖列 capabilities_override（item 274 片5）。

片4 之后 owner 配置面（`strategy.config`，21 个工具）只能按**角色**开通——想给一个
agent 开，就得给同角色的所有 agent 一起开。本列补「单个 agent」这一级：

- `NULL` = 跟随角色（历史行为，存量行全部落在这里，升级瞬间没人被改权限）；
- 非 NULL = **整份替换**角色 capabilities（不是并入）。整份替换才能同时支持
  「只给一个 agent 加 strategy.config」与以后「只从某个 agent 减 trading.write」。

读路径三处同一份口径（`shared/kernel/capabilities.effective_capabilities`）：
`/agent/me`（MCP tools/list 顺着它过滤）、trading 的 `agent_role_gate`（下单闸门）、
后台工具页。写路径只有 `PATCH /api/v1/admin/agents/{id}/capabilities`。

不加默认值、不重写表（PostgreSQL 11+ 加可空列只改目录）；downgrade 直接删列，
覆盖信息随之丢失，但角色能力不受影响——降级后所有 agent 回到「跟随角色」。

Revision ID: 20261244_agentcaps01
Revises: 20261243_rules01
Create Date: 2026-11-27
"""

from __future__ import annotations

from alembic import op

revision: str = "20261244_agentcaps01"
down_revision: str | None = "20261243_rules01"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE agent ADD COLUMN IF NOT EXISTS capabilities_override jsonb"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE agent DROP COLUMN IF EXISTS capabilities_override")
