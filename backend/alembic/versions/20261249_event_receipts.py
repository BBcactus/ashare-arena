"""Store per-event receipts for capability-negotiated wakes."""

import sqlalchemy as sa

from alembic import op

revision = "20261249_event_receipts"
down_revision = "20261248_news_batch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "wake_queue",
        sa.Column("item_receipts", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("news_batch_event", sa.Column("outcome", sa.Text()))
    op.add_column("news_batch_event", sa.Column("summary", sa.Text()))


def downgrade() -> None:
    op.drop_column("news_batch_event", "summary")
    op.drop_column("news_batch_event", "outcome")
    op.drop_column("wake_queue", "item_receipts")
