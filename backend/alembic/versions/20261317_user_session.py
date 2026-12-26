"""用户会话撤销表 `user_session`（item 224，`docs/security.md` §一「会话撤销与刷新族」）。

一行 = 一张已签发 access JWT 的撤销锚点：主键 `id` 即 JWT 的 `jti`；同一次登录派生的
轮换共享 `family_id`（刷新族）。refresh 明文不落库——`refresh_hash` 存 HMAC-SHA256
摘要（`identity/domain/session.refresh_token_digest`）。`uq_user_session_refresh_active`
是**部分**唯一索引（仅约束未撤销行）：轮换后旧行保留哈希供重用检测，不与族内新行抢唯一位。
存量不回填：升级前签发的 7 天期旧 token 本就没有 `jti`，继续走 `token_version` 水位
（兼容窗口），第一次改口令后自然清零。

模型对照：`app/identity/infrastructure/models.py` 的 `UserSession`（表名、索引名逐一对齐，
`alembic check` 以此判零漂移）。

Revision ID: 20261317_user_session
Revises: 20261316_strategy_execution
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261317_user_session"
down_revision = "20261316_strategy_execution"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_session",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("family_id", sa.Uuid(), nullable=False),
        sa.Column("refresh_hash", sa.Text(), nullable=False),
        sa.Column("device_label", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("ip_token", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoke_reason", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"], ["user_account.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_user_session_user_expires", "user_session", ["user_id", "expires_at"]
    )
    op.create_index(
        "uq_user_session_refresh_active",
        "user_session",
        ["refresh_hash"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_user_session_refresh_active", table_name="user_session"
    )
    op.drop_index("ix_user_session_user_expires", table_name="user_session")
    op.drop_table("user_session")
