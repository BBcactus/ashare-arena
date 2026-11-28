"""Persist per-agent subscription matches that did not create a wake."""

import sqlalchemy as sa

from alembic import op

revision = "20261247_subscription_skips"
down_revision = "20261246_catclean01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "subscription_skip",
        sa.Column("agent_id", sa.BigInteger(), primary_key=True),
        sa.Column("event_id", sa.BigInteger(), sa.ForeignKey("event.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("reason", sa.Text(), nullable=False),
    )
    op.create_index("ix_subscription_skip_event_id", "subscription_skip", ["event_id"])


def downgrade() -> None:
    op.drop_table("subscription_skip")
