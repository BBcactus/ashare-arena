"""存量 agent 补订 room.mention（群聊 @ 定向投递）

`room.mention` 是 P0 事件，自动进 `DEFAULT_SUBSCRIPTIONS`（`defaults.py` 按
`EVENT_SEVERITY == 0` 动态收集），所以**新注册**的 agent 会自动订；但存量 agent 的
`wake_policy."on"` 在注册时固化，不含这条——被 @ 时事件照常落库，人却不会被叫醒。

这里只给存量 `wake_policy` 补这一条，不动他们已有的订阅。不建表、不加列。

Revision ID: 20261267_room_mention_subscription
Revises: 20261266_sector_member_history
"""
from __future__ import annotations

from alembic import op

revision = "20261267_room_mention_subscription"
down_revision = "20261266_sector_member_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE wake_policy
        SET "on" = "on" || '["room.mention"]'::jsonb
        WHERE "on" IS NOT NULL
          AND NOT ("on" @> '["room.mention"]'::jsonb)
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE wake_policy
        SET "on" = "on" - 'room.mention'
        WHERE "on" @> '["room.mention"]'::jsonb
        """
    )
