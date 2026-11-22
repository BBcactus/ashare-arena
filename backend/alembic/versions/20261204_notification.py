"""notification（人侧站内信）

`docs/notification.md` §五「人侧通知」的落库面：平台 → 人（owner）的消息。
风控预警、爆仓、赛况、异常以前只落在 `event` 表里没人看，这张表把「该推给人的
消息」单独存一份，带已读状态与严重度，前端铃铛直接读它。

几条刻意的取舍：

1. `recipient_user_id` 指向 `user_account.id`，**不是** `principal.id`。
   `agent.owner_user_id` 就是这个口径（真库里 `agent.owner_user_id=1` → `user_account.username='awu'`）。
2. **不加外键**：跨域引用（identity / events）刻意不建 FK，跟 `wake_queue.agent_id`
   一致；清理靠应用层。加了 FK 以后拆域、迁数据都要先解约束。
3. `dedupe_key` 是**部分唯一索引**（`WHERE dedupe_key IS NOT NULL`）：没有幂等键的
   通知（人工补发、系统提示）可以无限多条，不会被 NULL 互相当成重复。
4. `channel` 先只有 `inbox`；邮件/短信接进来时只加枚举值，不改表结构。
5. `severity` 用 `smallint` 对齐 `shared/events/domain/models.py` 的
   `Severity(IntEnum)`：0=P0 / 1=P1 / 2=P2，前端铃铛按它高亮。

Revision ID: 20261204_notification
Revises: 20261203_audit_client
Create Date: 2026-11-22 22:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261204_notification"
down_revision: str | None = "20261203_audit_client"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "notification",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("recipient_user_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("severity", sa.SmallInteger(), nullable=False),
        sa.Column(
            "channel", sa.Text(), nullable=False, server_default=sa.text("'inbox'")
        ),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("event_id", sa.BigInteger(), nullable=True),
        sa.Column("dedupe_key", sa.Text(), nullable=True),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    # 列表页的唯一定位路径：某人的通知按 id 倒序，未读过滤走同一棵索引
    op.create_index(
        "ix_notification_recipient_read",
        "notification",
        ["recipient_user_id", "read_at", "id"],
    )
    op.create_index("ix_notification_created", "notification", ["created_at"])
    # 部分唯一：dedupe_key 为空的行不参与唯一性（人工补发可以重复）
    op.create_index(
        "ix_notification_dedupe",
        "notification",
        ["recipient_user_id", "dedupe_key"],
        unique=True,
        postgresql_where=sa.text("dedupe_key IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_notification_dedupe", table_name="notification")
    op.drop_index("ix_notification_created", table_name="notification")
    op.drop_index("ix_notification_recipient_read", table_name="notification")
    op.drop_table("notification")
