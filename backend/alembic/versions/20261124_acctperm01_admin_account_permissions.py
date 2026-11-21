"""admin_role: operator 增加账户管理权限
Revision ID: 20261124_acctperm01
Revises: 20261124_isolation01
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261124_acctperm01"
down_revision: str | None = "20261124_isolation01"
branch_labels = None
depends_on = None

NEW_PERMISSIONS = ["account:account:read", "account:account:write"]

role = sa.table(
    "admin_role",
    sa.column("name", sa.Text()),
    sa.column("permissions", sa.JSON()),
)


def upgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.select(role.c.name, role.c.permissions).where(role.c.name == "operator")
    ).all()
    for name, permissions in rows:
        current = list(permissions or [])
        merged = current + [item for item in NEW_PERMISSIONS if item not in current]
        bind.execute(
            role.update().where(role.c.name == name).values(permissions=merged)
        )


def downgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.select(role.c.name, role.c.permissions).where(role.c.name == "operator")
    ).all()
    for name, permissions in rows:
        kept = [item for item in (permissions or []) if item not in NEW_PERMISSIONS]
        bind.execute(
            role.update().where(role.c.name == name).values(permissions=kept)
        )
