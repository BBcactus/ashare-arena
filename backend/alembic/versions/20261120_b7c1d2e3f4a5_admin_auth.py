"""admin_auth

管理后台认证底座（`docs/admin-console.md` §1 / §5）：
- `admin_role`：角色 → 权限点 JSON 数组，迁移内置 4 个角色种子；
- `admin_user`：管理员账号（scrypt hash、失败计数、锁定、首登改密）；
- `admin_session`：Cookie 会话（只存 token 的 sha256）。

Revision ID: b7c1d2e3f4a5
Revises: 9236b9ef24ec
Create Date: 2026-11-20 17:45:00

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b7c1d2e3f4a5"
down_revision: str | None = "9236b9ef24ec"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OPERATOR_PERMISSIONS = [
    "contest:contest:read",
    "contest:contest:write",
    "contest:apply:approve",
    "contest:settle:write",
    "agent:agent:read",
    "agent:agent:write",
    "agent:agent:freeze",
    "agent:credential:rotate",
    "config:param:read",
    "config:param:write",
    "config:param:rollback",
    "risk:killswitch:write",
    "risk:param:write",
    "risk:mandate:write",
    "datasource:endpoint:read",
    "datasource:endpoint:write",
    "datasource:task:run",
    "event:stream:read",
    "event:stream:replay",
    "event:dlq:write",
    "task:job:read",
    "task:job:run",
    "task:job:pause",
    "audit:log:read",
]

ANALYST_PERMISSIONS = [
    "contest:contest:read",
    "agent:agent:read",
    "config:param:read",
    "datasource:endpoint:read",
    "event:stream:read",
    "task:job:read",
    "audit:log:read",
]

VIEWER_PERMISSIONS = [
    "event:stream:read",
    "task:job:read",
    "audit:log:read",
]


def upgrade() -> None:
    op.create_table(
        "admin_role",
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column(
            "permissions",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )

    op.create_table(
        "admin_user",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("username", sa.Text(), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column(
            "role",
            sa.Text(),
            sa.ForeignKey("admin_role.name", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column("failed_attempts", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "must_change_password",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("username", name="uq_admin_user_username"),
    )
    op.create_index("ix_admin_user_role", "admin_user", ["role"])
    op.create_index("ix_admin_user_status", "admin_user", ["status"])

    op.create_table(
        "admin_session",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "admin_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("admin_user.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("token_hash", sa.Text(), nullable=False),
        sa.Column("ip", sa.Text(), nullable=True),
        sa.Column("user_agent", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("idle_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("token_hash", name="uq_admin_session_token_hash"),
    )
    op.create_index(
        "ix_admin_session_user", "admin_session", ["admin_user_id", "created_at"]
    )
    op.create_index("ix_admin_session_expiry", "admin_session", ["expires_at"])

    roles = sa.table(
        "admin_role",
        sa.column("name", sa.Text()),
        sa.column("description", sa.Text()),
        sa.column("permissions", postgresql.JSONB()),
    )
    op.bulk_insert(
        roles,
        [
            {
                "name": "super_admin",
                "description": "超管：全权 + 管理员账号管理",
                "permissions": ["*"],
            },
            {
                "name": "operator",
                "description": "运营：比赛/Agent/事件/任务/数据源/配置读写 + 风控操作",
                "permissions": OPERATOR_PERMISSIONS,
            },
            {
                "name": "analyst",
                "description": "分析：全部模块只读 + 审计检索",
                "permissions": ANALYST_PERMISSIONS,
            },
            {
                "name": "viewer",
                "description": "只读：看板、事件、任务、审计",
                "permissions": VIEWER_PERMISSIONS,
            },
        ],
    )


def downgrade() -> None:
    op.drop_index("ix_admin_session_expiry", table_name="admin_session")
    op.drop_index("ix_admin_session_user", table_name="admin_session")
    op.drop_table("admin_session")
    op.drop_index("ix_admin_user_status", table_name="admin_user")
    op.drop_index("ix_admin_user_role", table_name="admin_user")
    op.drop_table("admin_user")
    op.drop_table("admin_role")
