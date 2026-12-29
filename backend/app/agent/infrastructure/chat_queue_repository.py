"""`ChatQueueRepositoryPort` 的 PostgreSQL 实现。"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import (
    Column,
    DateTime,
    String,
    Uuid,
    and_,
    func,
    or_,
    select,
    table,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.chat_queue import (
    ChatQueueAgentState,
    ChatQueueItem,
    ChatQueueStatus,
)
from app.agent.infrastructure.models import ChatQueueItemRow
from app.shared.events.infrastructure.models import RunRecord, WakeQueue
from app.shared.events.infrastructure.sql_store import advisory_lock

#: 只读投影身份域表（不 import 身份域 ORM，跨域只读走 table 投影）。
_AGENT = table(
    "agent",
    Column("id", Uuid),
    Column("status", String),
    Column("deleted_at", DateTime(timezone=True)),
)
_BRIDGE_CHANNEL = table(
    "bridge_channel",
    Column("agent_id", Uuid),
    Column("kind", String),
    Column("last_seen_at", DateTime(timezone=True)),
)

#: claimed/running 是已认领正在跑的轮；queued 只有已到期才代表「已派发待执行」。
_ACTIVE_WAKE_STATUSES = ("claimed", "running")
_OUTSTANDING_QUEUE_STATUSES = (
    ChatQueueStatus.QUEUED.value,
    ChatQueueStatus.CLAIMED.value,
    ChatQueueStatus.FAILED.value,
)


def _item(row: ChatQueueItemRow) -> ChatQueueItem:
    return ChatQueueItem(
        id=row.id,
        agent_id=row.agent_id,
        scope=row.scope,
        room_id=row.room_id,
        idempotency_key=row.idempotency_key,
        client_message_id=row.client_message_id,
        chat_message_id=row.chat_message_id,
        room_message_id=row.room_message_id,
        content=row.content,
        payload=dict(row.payload or {}),
        attachments=list(row.attachments or []),
        queue_mode=row.queue_mode,
        status=row.status,
        batch_id=row.batch_id,
        dispatch_batch_id=row.dispatch_batch_id,
        event_id=row.event_id,
        origin=row.origin,
        trace_id=row.trace_id,
        error_code=row.error_code,
        error_message=row.error_message,
        attempts=row.attempts,
        lease_until=row.lease_until,
        claimed_at=row.claimed_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        sent_at=row.sent_at,
        cancelled_at=row.cancelled_at,
        version=row.version,
        priority_order=row.priority_order,
    )


class SqlChatQueueRepository:
    """服务端队列仓储。所有状态更新都是条件更新，并发下不会重复领取/重复发。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def ensure_item(self, item: ChatQueueItem) -> tuple[ChatQueueItem, bool]:
        stmt = (
            pg_insert(ChatQueueItemRow)
            .values(
                agent_id=item.agent_id,
                scope=item.scope,
                room_id=item.room_id,
                idempotency_key=item.idempotency_key,
                client_message_id=item.client_message_id,
                chat_message_id=item.chat_message_id,
                room_message_id=item.room_message_id,
                content=item.content,
                payload=dict(item.payload or {}),
                attachments=list(item.attachments or []),
                queue_mode=item.queue_mode,
                status=item.status,
                batch_id=item.batch_id,
                dispatch_batch_id=item.dispatch_batch_id,
                event_id=item.event_id,
                origin=item.origin,
                trace_id=item.trace_id,
                error_code=item.error_code,
                error_message=item.error_message,
                attempts=item.attempts,
                lease_until=item.lease_until,
                claimed_at=item.claimed_at,
                created_at=item.created_at or func.now(),
                updated_at=item.updated_at or func.now(),
                sent_at=item.sent_at,
                cancelled_at=item.cancelled_at,
                version=item.version,
                priority_order=item.priority_order,
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(ChatQueueItemRow)
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        if row is not None:
            return _item(row), True
        existing = await self.get_item_by_key(item.idempotency_key)
        if existing is None:  # pragma: no cover - 唯一键冲突后必然可读回
            raise RuntimeError("chat queue item conflict without existing row")
        return existing, False

    async def get_item(self, item_id: int) -> ChatQueueItem | None:
        row = await self.session.get(ChatQueueItemRow, item_id)
        return _item(row) if row is not None else None

    async def get_item_by_key(self, idempotency_key: str) -> ChatQueueItem | None:
        row = (
            await self.session.execute(
                select(ChatQueueItemRow).where(
                    ChatQueueItemRow.idempotency_key == idempotency_key
                )
            )
        ).scalar_one_or_none()
        return _item(row) if row is not None else None

    async def list_items(
        self,
        *,
        agent_id: UUID | None = None,
        scope: str | None = None,
        room_id: int | None = None,
        statuses: Sequence[str] | None = None,
        after_id: int | None = None,
        limit: int = 200,
    ) -> list[ChatQueueItem]:
        stmt = select(ChatQueueItemRow)
        if agent_id is not None:
            stmt = stmt.where(ChatQueueItemRow.agent_id == agent_id)
        if scope is not None:
            stmt = stmt.where(ChatQueueItemRow.scope == scope)
        if room_id is not None:
            stmt = stmt.where(ChatQueueItemRow.room_id == room_id)
        if statuses is not None:
            if not statuses:
                return []
            stmt = stmt.where(ChatQueueItemRow.status.in_(list(statuses)))
        if after_id is not None:
            stmt = stmt.where(ChatQueueItemRow.id > after_id)
        # 派发顺序：优先项（按提升顺序 FIFO）在前，普通项按原 id FIFO 在后。
        stmt = stmt.order_by(
            ChatQueueItemRow.priority_order.is_(None).asc(),
            ChatQueueItemRow.priority_order.asc(),
            ChatQueueItemRow.id.asc(),
        ).limit(limit)
        rows = (await self.session.execute(stmt)).scalars().all()
        return [_item(row) for row in rows]

    async def list_recoverable_agent_ids(
        self, *, now: datetime, limit: int = 200
    ) -> list[UUID]:
        stmt = (
            select(ChatQueueItemRow.agent_id)
            .where(
                (ChatQueueItemRow.status == ChatQueueStatus.QUEUED.value)
                | (
                    (ChatQueueItemRow.status == ChatQueueStatus.CLAIMED.value)
                    & (ChatQueueItemRow.lease_until.is_not(None))
                    & (ChatQueueItemRow.lease_until <= now)
                )
            )
            .distinct()
            .order_by(ChatQueueItemRow.agent_id.asc())
            .limit(limit)
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def lock_agent(self, agent_id: UUID) -> None:
        await advisory_lock(self.session, agent_id)

    async def try_lock_agent(self, agent_id: UUID) -> bool:
        # 与 `advisory_lock` 同一把锁（hashtextextended(agent_id, 0)），只把等待换成立即返回
        got = await self.session.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": str(agent_id)},
        )
        return bool(got)

    async def expire_claims(
        self, agent_id: UUID, *, now: datetime, max_attempts: int
    ) -> list[ChatQueueItem]:
        rows = (
            await self.session.execute(
                select(ChatQueueItemRow)
                .where(
                    ChatQueueItemRow.agent_id == agent_id,
                    ChatQueueItemRow.status == ChatQueueStatus.CLAIMED.value,
                    ChatQueueItemRow.lease_until.is_not(None),
                    ChatQueueItemRow.lease_until <= now,
                )
                .order_by(ChatQueueItemRow.id.asc())
                .with_for_update()
            )
        ).scalars().all()
        recovered: list[ChatQueueItem] = []
        for row in rows:
            if row.attempts >= max_attempts:
                row.status = ChatQueueStatus.FAILED.value
                row.error_code = "chat.queue_dispatch_failed"
                row.error_message = "队列派发多次中断，已停止自动重试"
            else:
                row.status = ChatQueueStatus.QUEUED.value
                row.error_code = None
                row.error_message = None
            row.lease_until = None
            row.claimed_at = None
            row.updated_at = now
            row.version = (row.version or 0) + 1
            recovered.append(_item(row))
        if rows:
            await self.session.flush()
        return recovered

    async def agent_has_open_work(self, agent_id: UUID, *, now: datetime) -> bool:
        wake = (
            await self.session.execute(
                select(WakeQueue.id)
                .where(
                    WakeQueue.agent_id == agent_id,
                    or_(
                        WakeQueue.status.in_(_ACTIVE_WAKE_STATUSES),
                        and_(
                            WakeQueue.status == "queued",
                            or_(
                                WakeQueue.run_after.is_(None),
                                WakeQueue.run_after <= now,
                            ),
                        ),
                    ),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if wake is not None:
            return True
        run = (
            await self.session.execute(
                select(RunRecord.id)
                .where(
                    RunRecord.agent_id == agent_id,
                    RunRecord.state == "running",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if run is not None:
            return True
        claimed = (
            await self.session.execute(
                select(ChatQueueItemRow.id)
                .where(
                    ChatQueueItemRow.agent_id == agent_id,
                    ChatQueueItemRow.status == ChatQueueStatus.CLAIMED.value,
                    ChatQueueItemRow.lease_until > now,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        return claimed is not None

    async def agent_delivery_state(
        self, agent_id: UUID, *, now: datetime
    ) -> ChatQueueAgentState:
        agent = (
            await self.session.execute(
                select(_AGENT.c.status, _AGENT.c.deleted_at).where(
                    _AGENT.c.id == agent_id
                )
            )
        ).first()
        if agent is None:
            return ChatQueueAgentState(exists=False, status=None)
        last_seen_at = (
            await self.session.execute(
                select(_BRIDGE_CHANNEL.c.last_seen_at)
                .where(
                    _BRIDGE_CHANNEL.c.agent_id == agent_id,
                    _BRIDGE_CHANNEL.c.kind == "listener",
                    _BRIDGE_CHANNEL.c.last_seen_at.is_not(None),
                )
                .order_by(_BRIDGE_CHANNEL.c.last_seen_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        return ChatQueueAgentState(
            exists=True,
            status=agent.status,
            deleted_at=agent.deleted_at,
            listener_last_seen_at=last_seen_at,
            has_open_work=await self.agent_has_open_work(agent_id, now=now),
        )

    async def claim_items(
        self,
        item_ids: Sequence[int],
        *,
        now: datetime,
        lease_seconds: int,
    ) -> list[ChatQueueItem]:
        if not item_ids:
            return []
        lease_until = now + timedelta(seconds=lease_seconds)
        stmt = (
            update(ChatQueueItemRow)
            .where(
                ChatQueueItemRow.id.in_(list(item_ids)),
                ChatQueueItemRow.status == ChatQueueStatus.QUEUED.value,
            )
            .values(
                status=ChatQueueStatus.CLAIMED.value,
                attempts=ChatQueueItemRow.attempts + 1,
                claimed_at=now,
                lease_until=lease_until,
                updated_at=now,
                version=ChatQueueItemRow.version + 1,
                error_code=None,
                error_message=None,
            )
            .returning(ChatQueueItemRow)
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        return sorted((_item(row) for row in rows), key=lambda item: item.id or 0)

    async def mark_sent(
        self,
        item_ids: Sequence[int],
        *,
        dispatch_batch_id: str,
        event_id: int,
        now: datetime,
    ) -> list[ChatQueueItem]:
        if not item_ids:
            return []
        stmt = (
            update(ChatQueueItemRow)
            .where(
                ChatQueueItemRow.id.in_(list(item_ids)),
                ChatQueueItemRow.status == ChatQueueStatus.CLAIMED.value,
            )
            .values(
                status=ChatQueueStatus.SENT.value,
                dispatch_batch_id=dispatch_batch_id,
                event_id=event_id,
                sent_at=now,
                lease_until=None,
                updated_at=now,
                version=ChatQueueItemRow.version + 1,
                error_code=None,
                error_message=None,
            )
            .returning(ChatQueueItemRow)
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        return sorted((_item(row) for row in rows), key=lambda item: item.id or 0)

    async def mark_failed(
        self,
        item_ids: Sequence[int],
        *,
        code: str,
        message: str,
        now: datetime,
    ) -> list[ChatQueueItem]:
        if not item_ids:
            return []
        stmt = (
            update(ChatQueueItemRow)
            .where(
                ChatQueueItemRow.id.in_(list(item_ids)),
                ChatQueueItemRow.status.in_(
                    (
                        ChatQueueStatus.CLAIMED.value,
                        ChatQueueStatus.QUEUED.value,
                    )
                ),
            )
            .values(
                status=ChatQueueStatus.FAILED.value,
                error_code=code,
                error_message=message[:500],
                lease_until=None,
                updated_at=now,
                version=ChatQueueItemRow.version + 1,
            )
            .returning(ChatQueueItemRow)
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        return sorted((_item(row) for row in rows), key=lambda item: item.id or 0)

    async def cancel_item(self, item_id: int, *, now: datetime) -> ChatQueueItem | None:
        stmt = (
            update(ChatQueueItemRow)
            .where(
                ChatQueueItemRow.id == item_id,
                ChatQueueItemRow.status.in_(
                    (
                        ChatQueueStatus.QUEUED.value,
                        ChatQueueStatus.FAILED.value,
                    )
                ),
            )
            .values(
                status=ChatQueueStatus.CANCELLED.value,
                cancelled_at=now,
                updated_at=now,
                lease_until=None,
                version=ChatQueueItemRow.version + 1,
            )
            .returning(ChatQueueItemRow)
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return _item(row) if row is not None else None

    async def retry_item(self, item_id: int, *, now: datetime) -> ChatQueueItem | None:
        stmt = (
            update(ChatQueueItemRow)
            .where(
                ChatQueueItemRow.id == item_id,
                ChatQueueItemRow.status == ChatQueueStatus.FAILED.value,
            )
            .values(
                status=ChatQueueStatus.QUEUED.value,
                attempts=0,
                error_code=None,
                error_message=None,
                lease_until=None,
                claimed_at=None,
                updated_at=now,
                version=ChatQueueItemRow.version + 1,
            )
            .returning(ChatQueueItemRow)
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return _item(row) if row is not None else None

    async def update_queued_content(
        self,
        item_id: int,
        *,
        content: str,
        expected_version: int,
        now: datetime,
    ) -> ChatQueueItem | None:
        """queued 项改正文：状态与 version 双条件 CAS（防与 claim/取消/另一编辑并发）。"""
        stmt = (
            update(ChatQueueItemRow)
            .where(
                ChatQueueItemRow.id == item_id,
                ChatQueueItemRow.status == ChatQueueStatus.QUEUED.value,
                ChatQueueItemRow.version == expected_version,
            )
            .values(
                content=content,
                updated_at=now,
                version=ChatQueueItemRow.version + 1,
            )
            .returning(ChatQueueItemRow)
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return _item(row) if row is not None else None

    async def promote_item(
        self,
        item_id: int,
        *,
        agent_id: UUID,
        expected_version: int,
        now: datetime,
    ) -> ChatQueueItem | None:
        """queued 且未提升项设置下一个 priority_order；调用方须已持有 agent 锁。"""
        current_max = (
            await self.session.execute(
                select(func.coalesce(func.max(ChatQueueItemRow.priority_order), 0)).where(
                    ChatQueueItemRow.agent_id == agent_id
                )
            )
        ).scalar_one()
        next_order = int(current_max or 0) + 1
        stmt = (
            update(ChatQueueItemRow)
            .where(
                ChatQueueItemRow.id == item_id,
                ChatQueueItemRow.agent_id == agent_id,
                ChatQueueItemRow.status == ChatQueueStatus.QUEUED.value,
                ChatQueueItemRow.priority_order.is_(None),
                ChatQueueItemRow.version == expected_version,
            )
            .values(
                priority_order=next_order,
                updated_at=now,
                version=ChatQueueItemRow.version + 1,
            )
            .returning(ChatQueueItemRow)
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return _item(row) if row is not None else None

    async def count_open_priority_items(self, agent_id: UUID) -> int:
        return int(
            (
                await self.session.execute(
                    select(func.count(ChatQueueItemRow.id)).where(
                        ChatQueueItemRow.agent_id == agent_id,
                        ChatQueueItemRow.priority_order.is_not(None),
                        ChatQueueItemRow.status.in_(
                            (
                                ChatQueueStatus.QUEUED.value,
                                ChatQueueStatus.CLAIMED.value,
                                ChatQueueStatus.FAILED.value,
                            )
                        ),
                    )
                )
            ).scalar_one()
            or 0
        )
