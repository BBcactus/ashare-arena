"""Postgres 事务级 advisory lock：跨进程互斥，commit/rollback 自动释放。

用途（附件读写竞态）：发消息侧在「校验附件存在 → 写引用行 → commit」这段持有
`attachment:<storage_key>` 锁；清理侧在「复查引用 → 删文件 → commit」这段持有同一组
锁。两边都按 key 排序获取，避免交叉锁序死锁；先拿到锁的一方决定结果：
- 发消息先：清理等锁后复查能看到新提交的引用行 → 不删；
- 清理先：发消息等锁后 `exists()` 已经看不到文件 → 422「附件已过期」，也不会写出悬空引用。
"""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

#: 锁命名空间（与其它 advisory lock 用途隔开）。
ATTACHMENT_LOCK_NAMESPACE = "arena:attachment"


async def lock_attachment_keys(session: AsyncSession, keys: Iterable[str]) -> None:
    """按排序后的 key 逐个拿事务级锁（同一事务内一直持有到 commit/rollback）。"""
    for key in sorted({key for key in keys if key}):
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:value, 0))"),
            {"value": f"{ATTACHMENT_LOCK_NAMESPACE}:{key}"},
        )