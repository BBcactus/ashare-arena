"""room_reply_mode: 群聊回复模式（item 111 / S4a）

为什么加这一列：群聊目前只有 `@` 一个入口（`parse_mentions` 命中才投 `human.directive`，
无 @ 零唤醒），而 agent 的回复根本不投事件。要做「免 @ 的群聊摘要」，不能复用 P0
——一条 `@all` 在 8 人房会变成 8 个 full 会话，还绕过静默 / 唤醒数 / token 三道预算。

`reply_mode` 把「这个房间怎么唤醒成员」变成数据库里可判定的事实：

- `mention`（默认）：只有 `@名字` / `@all` 才唤醒，**与升级前逐字一致**，行为不变；
- `digest`（新）：免 @，每条消息进摘要，按 10 分钟窗口合并成一条 `room.digest`（P2）
  投给每个成员；`@all` 也降级成摘要，不再是 N 条 P0；agent 自己的回复/跳过都不触发。

服务端默认值刻意取 `mention`：升级瞬间没有任何存量房间因为新语义改变唤醒行为，
免 @ 必须由房间显式开启。

Revision ID: 20261228_room_reply_mode
Revises: 20261228_run_token_live
Create Date: 2026-11-24 19:40:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "20261228_room_reply_mode"
down_revision: str | None = "20261228_run_token_live"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "chat_room",
        sa.Column(
            "reply_mode",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'mention'"),
        ),
    )
    # 取值只允许两档（默认值已保证存量行合法，直接加约束不会失败）。
    # 名字传裸的 `reply_mode`——`NAMING_CONVENTION["ck"]` 会补成 `ck_chat_room_reply_mode`；
    # 传全名会得到 `ck_chat_room_ck_chat_room_reply_mode`（双前缀，见 20261206_audit_actor_type）。
    op.create_check_constraint(
        "reply_mode",
        "chat_room",
        "reply_mode IN ('mention', 'digest')",
    )


def downgrade() -> None:
    # 与 upgrade 对称：这里同样传裸名，`ck_%(table_name)s_%(constraint_name)s` 会补成
    # `ck_chat_room_reply_mode`。传全名会被再补一次前缀，得到不存在的
    # `ck_chat_room_ck_chat_room_reply_mode`，回滚直接报错。
    op.drop_constraint("reply_mode", "chat_room", type_="check")
    op.drop_column("chat_room", "reply_mode")
