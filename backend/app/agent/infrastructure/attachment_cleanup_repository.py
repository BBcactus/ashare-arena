"""孤儿附件清理的 Postgres 实现。

引用集合 = `chat_room_attachment.storage_key` ∪ `dm_attachment.storage_key`；
清理本身不写业务表，只落一条 append-only 审计（与上下文清理同口径）。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.infrastructure.models import ChatRoomAttachment, DmAttachment
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.advisory import lock_attachment_keys


class SqlAttachmentCleanupRepository:
    """`AttachmentCleanupPort` 的 SQLAlchemy 实现。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def referenced_storage_keys(self) -> set[str]:
        room_keys = (
            await self._session.execute(select(ChatRoomAttachment.storage_key))
        ).scalars()
        dm_keys = (
            await self._session.execute(select(DmAttachment.storage_key))
        ).scalars()
        return set(room_keys) | set(dm_keys)

    async def lock_storage_keys(self, keys: list[str]) -> None:
        """与发消息侧同一组 advisory lock（排序获取，持有到本事务 commit）。"""
        await lock_attachment_keys(self._session, keys)

    async def record_audit(self, *, action: str, detail: dict[str, Any]) -> None:
        await audit_record(
            self._session,
            AuditRecord(
                actor_type="system",
                actor_id="scheduler",
                action=action,
                subject_type="system",
                result="success",
                detail=detail,
            ),
        )

    async def commit(self) -> None:
        await self._session.commit()