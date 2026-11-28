"""Link individual news events to the wake that delivers their window."""
import sqlalchemy as sa

from alembic import op

revision = "20261248_news_batch"
down_revision = "20261247_subscription_skips"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "news_batch_event",
        sa.Column("agent_id", sa.BigInteger(), primary_key=True),
        sa.Column("event_id", sa.BigInteger(), sa.ForeignKey("event.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("wake_id", sa.BigInteger(), sa.ForeignKey("wake_queue.id", ondelete="CASCADE"), nullable=False),
    )
    op.create_index("ix_news_batch_event_wake_id", "news_batch_event", ["wake_id"])
    op.create_index("ix_news_batch_event_event_id", "news_batch_event", ["event_id"])


def downgrade() -> None:
    op.drop_table("news_batch_event")
