"""认证节流表 `auth_throttle`（VULN-05：登录防爆破 / 注册限流）。

按 key 一行的失败计数/锁定或固定窗口配额；行锁（SELECT ... FOR UPDATE）保证并发
与多实例下不超发。只加新表，不改既有表；downgrade 直接删表（回滚会丢计数状态，
不影响账户数据）。
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261291_auth_throttle"
down_revision = "20261290_order_skip_visibility"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "auth_throttle",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("failures", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_auth_throttle")),
    )
    # 保留期清扫按 updated_at 过滤（见 SqlAuthThrottle.cleanup_expired）
    op.create_index(
        "ix_auth_throttle_updated_at", "auth_throttle", ["updated_at"]
    )


def downgrade() -> None:
    op.drop_table("auth_throttle")
