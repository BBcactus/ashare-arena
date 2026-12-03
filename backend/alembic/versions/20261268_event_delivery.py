"""投递账本 `event_delivery`（事件驱动通道 S1）。

一条事件「该给谁、走到哪一态」的持久化事实：内部通道（user/room/notification）
规划时直接写终态 `acked`；外部通道（feishu/webhook）由 dispatcher 推进
delivered → claimed → consumed → acked。字段与状态机见
`docs/design/event-driven-channels-feishu.md` §4.4 / §5.1。

Revision ID: 20261268_event_delivery
Revises: 20261267_room_mention_subscription
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261268_event_delivery"
down_revision = "20261267_room_mention_subscription"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "event_delivery",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "event_id",
            sa.BigInteger(),
            sa.ForeignKey("event.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("consumer_kind", sa.Text(), nullable=False),
        sa.Column("consumer_id", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("pattern", sa.Text()),
        sa.Column("gate", sa.Text()),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("outcome", sa.Text()),
        sa.Column(
            "payload",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("attempts", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("max_attempts", sa.BigInteger(), nullable=False, server_default=sa.text("5")),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("external_ref", sa.Text()),
        sa.Column("last_error", sa.Text()),
        sa.Column(
            "delivered_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.Column("acked_at", sa.DateTime(timezone=True)),
        sa.Column("wake_id", sa.BigInteger()),
        sa.Column("run_id", sa.BigInteger()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("event_id", "consumer_kind", "consumer_id", "mode"),
    )
    op.create_index("ix_event_delivery_due", "event_delivery", ["status", "next_attempt_at"])
    op.create_index("ix_event_delivery_event", "event_delivery", ["event_id"])
    op.create_index("ix_event_delivery_kind", "event_delivery", ["consumer_kind", "status"])


def downgrade() -> None:
    op.drop_index("ix_event_delivery_kind", table_name="event_delivery")
    op.drop_index("ix_event_delivery_event", table_name="event_delivery")
    op.drop_index("ix_event_delivery_due", table_name="event_delivery")
    op.drop_table("event_delivery")
