"""对话队列项：编辑并发版本与「立即发送」优先顺序（Item #537）。

`version` 用于 queued 项编辑/提升的 CAS，`priority_order` 表示用户在当前轮运行中
点「立即发送」后，该项排在当前轮完成后的优先下一项（同 agent 按提升顺序 FIFO，
不是 ACP pause/steer/resume）。

Revision ID: 20261304_chat_queue_priority
Revises: 20261303_chat_queue
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261304_chat_queue_priority"
down_revision = "20261303_chat_queue"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "chat_queue_item",
        sa.Column("version", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "chat_queue_item",
        sa.Column("priority_order", sa.BigInteger(), nullable=True),
    )
    op.create_index(
        "uq_chat_queue_priority_order",
        "chat_queue_item",
        ["agent_id", "priority_order"],
        unique=True,
        postgresql_where=sa.text("priority_order IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_chat_queue_priority_order", table_name="chat_queue_item")
    op.drop_column("chat_queue_item", "priority_order")
    op.drop_column("chat_queue_item", "version")
