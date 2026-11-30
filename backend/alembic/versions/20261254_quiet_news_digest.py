"""Quiet-period news digest: mark skipped news as already delivered in a wake prompt.

静默期资讯摘要（owner 2026-11-30）：`subscription_skip` 里 `reason='quiet_hours'` 的行是
「静默期被跳过、从未进过任何资讯批」的新闻——agent 永远看不到。窗口结束后第一次唤醒把它
补进上下文，`digest_delivered_at` 记录「这份摘要已经给过了」，同一窗口每个 agent 只附一次。

部分索引只覆盖待补的行（绝大多数跳过行永远不进索引），摘要查询不随表增长变慢。
"""
import sqlalchemy as sa

from alembic import op

revision = "20261254_quiet_news_digest"
down_revision = "20261253_index_catalog_seed"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "subscription_skip",
        sa.Column("digest_delivered_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_subscription_skip_quiet_pending",
        "subscription_skip",
        ["agent_id"],
        postgresql_where=sa.text(
            "reason = 'quiet_hours' AND digest_delivered_at IS NULL"
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_subscription_skip_quiet_pending", table_name="subscription_skip")
    op.drop_column("subscription_skip", "digest_delivered_at")
