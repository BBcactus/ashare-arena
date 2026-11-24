"""room_digest_window: 群聊 digest 多档窗口（item 111 / S4b）

为什么加这一列：S4a 的 digest 只有「10 分钟一条」一档，房间没法表达「这个群信息量大，
我想每小时收一次」。档位必须是房间级、存库、可迁移的事实，而不是进程内常量——否则
改档要重启，且多进程读到的档位不一致。

两档的语义：
- `600`（默认，与 S4a 逐字一致）：盘中讨论，10 分钟合并一次；
- `3600`：低频房间 / 长会，1 小时合并一次。

滑窗查询与桶化 `dedupe_key` 都按这一列计算，`SendRoomMessage` 每条消息重新读房间，
所以档位切换后下一条消息立即按新窗口桶化，不需要重启进程。

Revision ID: 20261229_room_digest_window
Revises: 20261228_room_reply_mode
Create Date: 2026-11-24 20:40:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "20261229_room_digest_window"
down_revision: str | None = "20261228_room_reply_mode"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "chat_room",
        sa.Column(
            "digest_window_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("600"),
        ),
    )
    # 名字传裸的 `digest_window_seconds`，NAMING_CONVENTION 补成
    # `ck_chat_room_digest_window_seconds`（传全名会双前缀，见 20261228_room_reply_mode）。
    op.create_check_constraint(
        "digest_window_seconds",
        "chat_room",
        "digest_window_seconds IN (600, 3600)",
    )


def downgrade() -> None:
    op.drop_constraint("digest_window_seconds", "chat_room", type_="check")
    op.drop_column("chat_room", "digest_window_seconds")
