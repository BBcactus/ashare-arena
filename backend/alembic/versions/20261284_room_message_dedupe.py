"""房间消息去重：`(room_id, meta->>'dedupe_key')` 部分唯一索引（审计 P1-1）。

`SqlRoomRepository.append_message` 原来是应用层 check-then-insert：并发请求同时
查不到、随后各插一条，审计实测 20 并发同 key → 19 条重复消息，而且每条插入都
再发 mention/message 事件 → 重复唤醒。唯一索引是最终防线；应用层撞索引时回查
已有消息按幂等返回（SAVEPOINT 隔离，不污染外层事务）。

存量数据：修复前已经可能落进重复行（这正是审计复现的场景），直接建唯一索引会
失败。先把同 key 的第 2 条起**摘掉** `meta.dedupe_key`——内容/审计全保留，只是
让它们不再占用去重槽位；`find_message_by_dedupe` 取 id 最小的一条，语义与修复前
一致。摘 key 而不是改写成 `{key}#dup-{id}`：改写出来的值可能与存量合法 key 撞车
（对抗评审 F-2：同房间已有 `X#dup-2` 时再改写出一条 `X#dup-2`，建索引直接
UniqueViolation、部署阻塞），摘 key 不产生任何新 key 值。

重排覆盖 `meta->>'dedupe_key' IS NOT NULL` 的**全部**行（不只是 JSON 字符串）：
数字 / 布尔 / 对象经 `->>` 取出来同样是文本，照样进唯一索引、照样会撞车（增量
评审 F-A：两行 `{"dedupe_key": 5}` 或 `"5"` 与 `5` 混排，只重排字符串时建索引
UniqueViolation、upgrade 中止）。JSON null 是唯一的例外：`{"dedupe_key": null}`
（手工 / 第三方数据）在 `meta->>` 里是 SQL NULL，旧写法 `jsonb_set(..., to_jsonb(NULL))`
会把整行 meta 置 NULL 触发 NOT NULL（对抗评审 F-3）；JSON null 在部分唯一索引里
本来就是互不冲突的 NULL，不需要也不应该动，所以按 `meta->>'dedupe_key' IS NOT NULL`
过滤（而不是 `meta ? 'dedupe_key'`，后者会把 JSON null 也捞进来）。

部署窗口（对抗评审 F-4）：迁移先跑重排 UPDATE（ROW EXCLUSIVE，不挡插入）再
CREATE UNIQUE INDEX（ACCESS EXCLUSIVE）。升级期间**旧代码**若并发写入同 key 重复行，
建索引会因 UniqueViolation 失败并整体回滚（数据不变、`alembic_version` 不动）；
停写后重跑即可。非 CONCURRENTLY 建索引期间该表写入会被短暂阻塞，群聊消息表小、
窗口很短，可接受。

downgrade 只删索引、不恢复被摘掉的 key：恢复会让重复行重新违反唯一性，且这些行
本来就该按幂等合并。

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

#: 同 `(room_id, dedupe_key)` 只留 id 最小的一行占槽位，其余行摘掉 key。
#: 分区键与唯一索引键完全一致（`meta->>'dedupe_key'` 文本）：数字 / 布尔 / 对象与
#: 字符串只要文本相同就落在同一分区，因此不会漏掉任何会撞索引的行；JSON null 的
#: `->>` 是 SQL NULL，不进分区（它在部分唯一索引里本来就不冲突）。
REKEY_SQL = """
WITH ranked AS (
    SELECT id,
           row_number() OVER (
               PARTITION BY room_id, meta ->> 'dedupe_key'
               ORDER BY id
           ) AS rn
      FROM chat_room_message
     WHERE meta ->> 'dedupe_key' IS NOT NULL
)
UPDATE chat_room_message m
   SET meta = m.meta - 'dedupe_key'
  FROM ranked r
 WHERE m.id = r.id
   AND r.rn > 1
"""


def upgrade() -> None:
    op.execute(REKEY_SQL)
    op.create_index(
        INDEX_NAME,
        "chat_room_message",
        ["room_id", sa.text("(meta ->> 'dedupe_key')")],
        unique=True,
        postgresql_where=sa.text("meta ? 'dedupe_key'"),
    )


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="chat_room_message")
