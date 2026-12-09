"""房间消息去重：`(room_id, meta->>'dedupe_key')` 部分唯一索引（审计 P1-1）。

`SqlRoomRepository.append_message` 原来是应用层 check-then-insert：并发请求同时
查不到、随后各插一条，审计实测 20 并发同 key → 19 条重复消息，而且每条插入都
再发 mention/message 事件 → 重复唤醒。唯一索引是最终防线；应用层撞索引时回查
已有消息按幂等返回（SAVEPOINT 隔离，不污染外层事务）。

存量数据：修复前已经可能落进重复行（这正是审计复现的场景），直接建唯一索引会
失败。先把同 key 的第 2 条起改成 `{key}#dup-{id}`——内容/审计全保留，只让它们
不再占用去重槽位；`find_message_by_dedupe` 取 id 最小的一条，语义与修复前一致。

Revision ID: 20261284_room_message_dedupe
Revises: 20261283_auction_settlement_id
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261284_room_message_dedupe"
down_revision = "20261283_auction_settlement_id"
branch_labels = None
depends_on = None

INDEX_NAME = "ux_chat_room_message_dedupe"


def upgrade() -> None:
    # 重复行重新打 key（不可逆：downgrade 不会改回来——改回来会重新违反唯一性）
    op.execute(
        """
        WITH ranked AS (
            SELECT id,
                   row_number() OVER (
                       PARTITION BY room_id, meta ->> 'dedupe_key'
                       ORDER BY id
                   ) AS rn
              FROM chat_room_message
             WHERE meta ? 'dedupe_key'
        )
        UPDATE chat_room_message m
           SET meta = jsonb_set(
                   m.meta,
                   '{dedupe_key}',
                   to_jsonb((m.meta ->> 'dedupe_key') || '#dup-' || m.id)
               )
          FROM ranked r
         WHERE m.id = r.id
           AND r.rn > 1
        """
    )
    op.create_index(
        INDEX_NAME,
        "chat_room_message",
        ["room_id", sa.text("(meta ->> 'dedupe_key')")],
        unique=True,
        postgresql_where=sa.text("meta ? 'dedupe_key'"),
    )


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="chat_room_message")
