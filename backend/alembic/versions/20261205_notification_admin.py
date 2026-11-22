"""admin_role: 通知通道权限（notification:notification:read / write）

`docs/admin-console.md` §3.4「通知测试」落地后，管理端要能看全站通知、发测试消息。

- `operator`：读 + 写（检索 / 统计 / 通道状态 / 发送测试）
- `analyst`：只读
- `super_admin`：`*`，不用动
- `viewer`：**不给**——全站通知里有别人的风控预警与爆仓消息，不属于「只读角色该看的运行状态」

**幂等**：逐条 `UPDATE ... WHERE NOT permissions @> '["<权限点>"]'::jsonb`，
重复跑不会把同一权限追加两次（用数组整体 `@>` 判断会在「只缺一条」时
把已有的那条也再追加一遍，所以按单条循环）。

Revision ID: 20261205_notification_admin
Revises: 20261204_notification
Create Date: 2026-11-22 22:20:00.000000
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision: str = "20261205_notification_admin"
down_revision: str | None = "20261204_notification"
branch_labels = None
depends_on = None

GRANTS: dict[str, list[str]] = {
    "operator": [
        "notification:notification:read",
        "notification:notification:write",
    ],
    "analyst": ["notification:notification:read"],
}

_GRANT_SQL = sa.text(
    """
    UPDATE admin_role
       SET permissions = permissions || CAST(:grant AS jsonb)
     WHERE name = :role_name
       AND NOT permissions @> CAST(:grant AS jsonb)
    """
)

_REVOKE_SQL = sa.text(
    """
    UPDATE admin_role
       SET permissions = permissions - CAST(:permission AS text)
     WHERE name = :role_name
       AND permissions @> CAST(:single AS jsonb)
    """
)


def upgrade() -> None:
    bind = op.get_bind()
    for role_name, granted in GRANTS.items():
        for permission in granted:
            payload = json.dumps([permission])
            bind.execute(
                _GRANT_SQL,
                {"role_name": role_name, "grant": payload},
            )


def downgrade() -> None:
    bind = op.get_bind()
    for role_name, granted in GRANTS.items():
        for permission in granted:
            bind.execute(
                _REVOKE_SQL,
                {
                    "role_name": role_name,
                    "permission": permission,
                    "single": json.dumps([permission]),
                },
            )
