"""admin_role: 用户管理权限（identity:user:read / write）

operator 可管用户（建号、重置口令、启停用），analyst 只读。
super_admin 是 `*`，不用改。
Revision ID: 20261125_userperm01
Revises: 20261125_states01
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261125_userperm01"
down_revision: str | None = "20261125_states01"
branch_labels = None
depends_on = None

GRANTS: dict[str, list[str]] = {
    "operator": ["identity:user:read", "identity:user:write"],
    "analyst": ["identity:user:read"],
}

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
