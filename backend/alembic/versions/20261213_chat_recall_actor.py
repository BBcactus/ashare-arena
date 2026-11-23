"""chat_recall_actor: 撤回的操作者与理由（item 130）

撤回范围从「群聊 + 本人」补到「自己发的 / 自己名下 agent 发的，群聊与单聊都算」，
窗口仍是 2 分钟。既然不再只有「本人撤自己」这一种，写侧得记下**是谁动的手**，
否则审计看到一行 `recalled_at` 无从归因：

- `chat_room_message`：原来只有 `recalled_at`，补 `recalled_by` / `recalled_reason`；
- `chat_message`（单聊）：原来**没有撤回字段**，一次补齐三个。

`recalled_by` 取值 `human:<user_id>` / `agent:<agent_id>`（与事件中枢的 origin
口径一致，见 `docs/event-catalog.md`）。正文一律保留：撤回是「读侧不显示」，
不是物理删除，审计要能查原文。

Revision ID: 20261213_chat_recall_actor
Revises: 20261212_account_equity_daily
Create Date: 2026-11-24 00:45:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261213_chat_recall_actor"
down_revision: str | None = "20261212_account_equity_daily"
branch_labels = None
depends_on = None

_COLUMNS = ("recalled_by", "recalled_reason")


def upgrade() -> None:
    op.add_column("chat_room_message", sa.Column("recalled_by", sa.Text(), nullable=True))
    op.add_column("chat_room_message", sa.Column("recalled_reason", sa.Text(), nullable=True))
    op.add_column(
        "chat_message",
        sa.Column("recalled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("chat_message", sa.Column("recalled_by", sa.Text(), nullable=True))
    op.add_column("chat_message", sa.Column("recalled_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    for column in reversed(("recalled_at", *_COLUMNS)):
        op.drop_column("chat_message", column)
    for column in reversed(_COLUMNS):
        op.drop_column("chat_room_message", column)
