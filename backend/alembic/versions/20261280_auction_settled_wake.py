"""S3：竞价结算事件 `trading.auction_settled` 的存量订阅回填。

新事件在 `DEFAULT_SUBSCRIPTIONS` 里只对**新建** agent 生效；存量 agent 的
`wake_policy."on"` 是创建时快照。09:25 结算唤醒只有挂了竞价单的账户会收到，
所以只给「仍在收成交通知（`trading.order_filled`）」的 active agent 补——
已经静默、连成交都不收的 agent 不该被竞价结算叫醒。

Revision ID: 20261280_auction_settled_wake
Revises: 20261279_auction_matching
"""

from __future__ import annotations

from alembic import op

revision = "20261280_auction_settled_wake"
down_revision = "20261279_auction_matching"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE wake_policy wp
           SET "on" = wp."on" || '["trading.auction_settled"]'::jsonb
         WHERE jsonb_typeof(wp."on") = 'array'
           AND wp."on" @> '["trading.order_filled"]'::jsonb
           AND NOT (wp."on" @> '["trading.auction_settled"]'::jsonb)
           AND EXISTS (
                 SELECT 1 FROM agent a
                  WHERE a.id = wp.agent_id
                    AND a.status = 'active'
                    AND a.deleted_at IS NULL
               )
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE wake_policy
           SET "on" = "on" - 'trading.auction_settled'
         WHERE jsonb_typeof("on") = 'array'
           AND "on" @> '["trading.auction_settled"]'::jsonb
        """
    )
