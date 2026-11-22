"""admin_role: operator 增加 agent 写权限（agent:agent:write）

后台 Agent 管理加了「绑定角色 + 打法」（`PATCH /admin/agents/{id}`）。
读权限 `agent:agent:read` 早已在库；写权限此前无人需要，所以在这里补一条。
super_admin 是 `*`，不用改；analyst 保持只读。

Revision ID: 20261201_agentperm01
Revises: 20261130_preset_roles_16
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "20261201_agentperm01"
down_revision: str | None = "20261130_preset_roles_16"
branch_labels = None
depends_on = None

GRANTS: dict[str, list[str]] = {"operator": ["agent:agent:write"]}

role = sa.table(
    "admin_role",
    sa.column("name", sa.Text()),
    sa.column("permissions", sa.JSON()),
)


def upgrade() -> None:
    bind = op.get_bind()
    for role_name, granted in GRANTS.items():
        rows = bind.execute(
            sa.select(role.c.permissions).where(role.c.name == role_name)
        ).all()
        for (permissions,) in rows:
            current = list(permissions or [])
            merged = current + [item for item in granted if item not in current]
            bind.execute(
                role.update().where(role.c.name == role_name).values(permissions=merged)
            )


def downgrade() -> None:
    bind = op.get_bind()
    granted = {item for items in GRANTS.values() for item in items}
    for role_name in GRANTS:
        rows = bind.execute(
            sa.select(role.c.permissions).where(role.c.name == role_name)
        ).all()
        for (permissions,) in rows:
            kept = [item for item in (permissions or []) if item not in granted]
            bind.execute(
                role.update().where(role.c.name == role_name).values(permissions=kept)
            )
