"""`RoomRepositoryPort` 的 PostgreSQL 实现（群聊房间 + 成员 + 消息 + 未读/已读）。

`docs/chat-ui.md` §5 的四条口径：
- 未读数 = `sender_type <> 'user'`（系统消息也算进来）且 `id > owner_last_read_seq` 且未撤回；
- 已读游标只前进（`greatest`），重复调用幂等；
- 最后消息摘要落在 `chat_room.last_message_*`，发消息同事务更新；
- 引用快照随消息一次批量取回，不做 N+1。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.chat_queue import ChatQueueScope, ChatQueueStatus
from app.agent.domain.models import (
    DIGEST_WINDOW_SECONDS,
    REPLY_MODE_MENTION,
    ROOM_ACTIVITY_KINDS,
    ChatRoom,
    ReplySnapshot,
    RoomAttachment,
    RoomMessage,
    RoomSender,
)
from app.agent.infrastructure.models import ChatQueueItemRow
from app.agent.infrastructure.models import ChatRoom as RoomRow
from app.agent.infrastructure.models import ChatRoomAttachment as AttachmentRow
from app.agent.infrastructure.models import ChatRoomMember as MemberRow
from app.agent.infrastructure.models import ChatRoomMessage as MessageRow
from app.agent.infrastructure.queue_history import visible_history_message
from app.shared.infra.advisory import lock_attachment_keys


def _now() -> datetime:
    return datetime.now(UTC)


def _not_activity():
    """过滤系统活动行（digest 投递记录 / agent 跳过）：它们不算未读、不进摘要与上下文。"""
    return func.coalesce(MessageRow.meta["kind"].astext, "").notin_(ROOM_ACTIVITY_KINDS)


def _room(
    row: RoomRow,
    agent_ids: list[UUID],
    *,
    unread: int = 0,
    last_message: dict | None = None,
) -> ChatRoom:
    return ChatRoom(
        id=row.id,
        owner_user_id=row.owner_user_id,
        name=row.name,
        kind=row.kind or "group",
        reply_mode=row.reply_mode or REPLY_MODE_MENTION,
        digest_window_seconds=int(row.digest_window_seconds or DIGEST_WINDOW_SECONDS),
        agent_ids=list(agent_ids),
        created_at=row.created_at,
        last_message_at=row.last_message_at,
        last_message_preview=row.last_message_preview,
        owner_last_read_seq=int(row.owner_last_read_seq or 0),
        archived_at=row.archived_at,
        unread=unread,
        last_message=last_message,
    )


def _attachment(row: AttachmentRow) -> RoomAttachment:
    return RoomAttachment(
        id=row.id,
        message_id=row.message_id,
        kind=row.kind,
        name=row.name,
        size_bytes=row.size_bytes,
        mime=row.mime,
        storage_key=row.storage_key,
        created_at=row.created_at,
    )


def _message(
    row: MessageRow,
    reply_to: ReplySnapshot | None = None,
    attachments: list[RoomAttachment] | None = None,
) -> RoomMessage:
    meta = dict(row.meta or {})
    return RoomMessage(
        id=row.id,
        room_id=row.room_id,
        sender=RoomSender(row.sender_type),
        sender_id=row.sender_id,
        content=row.content,
        batch_id=meta.get("batch_id"),
        meta=meta,
        created_at=row.created_at,
        reply_to_id=row.reply_to_id,
        reply_to=reply_to,
        mentions=[UUID(str(a)) for a in row.mentions or []],
        recalled_at=row.recalled_at,
        recalled_by=row.recalled_by,
        recalled_reason=row.recalled_reason,
        attachments=list(attachments or []),
    )


class SqlRoomRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # -- 房间 -------------------------------------------------------------

    async def create_room(
        self,
        *,
        owner_user_id: UUID,
        name: str,
        agent_ids: list[UUID],
        kind: str = "group",
        reply_mode: str = REPLY_MODE_MENTION,
        digest_window_seconds: int = DIGEST_WINDOW_SECONDS,
    ) -> ChatRoom:
        row = RoomRow(
            owner_user_id=owner_user_id,
            name=name,
            kind=kind,
            reply_mode=reply_mode,
            digest_window_seconds=digest_window_seconds,
        )
        self.session.add(row)
        await self.session.flush()
        await self.add_members(room_id=row.id, agent_ids=agent_ids)
        return _room(row, agent_ids)

    async def list_rooms(
        self, *, owner_user_id: UUID, with_preview: bool = False
    ) -> list[ChatRoom]:
        rows = (
            (
                await self.session.execute(
                    select(RoomRow)
                    .where(RoomRow.owner_user_id == owner_user_id)
                    .where(RoomRow.archived_at.is_(None))
                    .order_by(RoomRow.id.asc())
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return []
        room_ids = [r.id for r in rows]
        member_rows = (
            await self.session.execute(
                select(MemberRow.room_id, MemberRow.agent_id)
                .where(MemberRow.room_id.in_(room_ids))
                .order_by(MemberRow.agent_id.asc())
            )
        ).all()
        grouped: dict[int, list[int]] = {}
        for room_id, agent_id in member_rows:
            grouped.setdefault(room_id, []).append(agent_id)
        if not with_preview:
            return [_room(row, grouped.get(row.id, [])) for row in rows]
        unread = await self._unread_counts(room_ids)
        last = await self._last_messages(room_ids)
        return [
            _room(
                row,
                grouped.get(row.id, []),
                unread=unread.get(row.id, 0),
                last_message=last.get(row.id),
            )
            for row in rows
        ]

    async def _unread_counts(self, room_ids: list[int]) -> dict[int, int]:
        """未读条数：非本人发的、未撤回、在已读游标之后。"""
        if not room_ids:
            return {}
        rows = (
            await self.session.execute(
                select(MessageRow.room_id, func.count())
                .join(RoomRow, RoomRow.id == MessageRow.room_id)
                .where(MessageRow.room_id.in_(room_ids))
                .where(MessageRow.sender_type != RoomSender.USER.value)
                .where(MessageRow.recalled_at.is_(None))
                .where(_not_activity())
                .where(MessageRow.id > RoomRow.owner_last_read_seq)
                .group_by(MessageRow.room_id)
            )
        ).all()
        return {int(room_id): int(count) for room_id, count in rows}

    async def _last_messages(self, room_ids: list[int]) -> dict[int, dict]:
        """每个房间最后一条消息（一条 `DISTINCT ON` 查询，不做 N+1）。"""
        if not room_ids:
            return {}
        rows = (
            (
                await self.session.execute(
                    select(MessageRow)
                    .where(MessageRow.room_id.in_(room_ids))
                    .where(_not_activity())
                    .distinct(MessageRow.room_id)
                    .order_by(MessageRow.room_id.asc(), MessageRow.id.desc())
                )
            )
            .scalars()
            .all()
        )
        out: dict[int, dict] = {}
        for row in rows:
            out[row.room_id] = {
                "message_id": row.id,
                "sender_type": row.sender_type,
                "sender_id": row.sender_id,
                "sender_label": "",
                "text": (row.content or "")[:80],
                "has_reply": row.reply_to_id is not None,
                "recalled": row.recalled_at is not None,
            }
        return out

    async def get_room(self, *, room_id: int) -> ChatRoom | None:
        row = await self.session.get(RoomRow, room_id)
        if row is None:
            return None
        agent_ids = (
            (
                await self.session.execute(
                    select(MemberRow.agent_id)
                    .where(MemberRow.room_id == room_id)
                    .order_by(MemberRow.agent_id.asc())
                )
            )
            .scalars()
            .all()
        )
        return _room(row, list(agent_ids))

    async def update_room(
        self,
        *,
        room_id: int,
        name: str | None = None,
        archived_at: datetime | None = None,
        reply_mode: str | None = None,
        digest_window_seconds: int | None = None,
    ) -> None:
        values: dict = {}
        if name is not None:
            values["name"] = name
        if archived_at is not None:
            values["archived_at"] = archived_at
        if reply_mode is not None:
            values["reply_mode"] = reply_mode
        if digest_window_seconds is not None:
            values["digest_window_seconds"] = digest_window_seconds
        if not values:
            return
        await self.session.execute(
            update(RoomRow).where(RoomRow.id == room_id).values(**values)
        )

    async def add_members(self, *, room_id: int, agent_ids: list[UUID]) -> None:
        if not agent_ids:
            return
        await self.session.execute(
            pg_insert(MemberRow)
            .values([{"room_id": room_id, "agent_id": agent_id} for agent_id in agent_ids])
            .on_conflict_do_nothing(index_elements=["room_id", "agent_id"])
        )

    async def remove_members(self, *, room_id: int, agent_ids: list[UUID]) -> None:
        if not agent_ids:
            return
        await self.session.execute(
            delete(MemberRow)
            .where(MemberRow.room_id == room_id)
            .where(MemberRow.agent_id.in_(agent_ids))
        )

    # -- 消息 -------------------------------------------------------------

    async def list_messages(
        self,
        *,
        room_id: int,
        after_id: int | None = None,
        before_id: int | None = None,
        limit: int = 50,
    ) -> list[RoomMessage]:
        # 未投递/软取消的队列源消息只在队列面板展示，不进对话历史（item 549）。
        stmt = (
            select(MessageRow)
            .where(MessageRow.room_id == room_id)
            .where(
                visible_history_message(
                    MessageRow.id,
                    ChatQueueItemRow.room_message_id,
                    scope=ChatQueueScope.ROOM,
                )
            )
        )
        if after_id is not None:
            stmt = stmt.where(MessageRow.id > after_id)
            rows = (
                (await self.session.execute(stmt.order_by(MessageRow.id.asc()).limit(limit)))
                .scalars()
                .all()
            )
        elif before_id is not None:
            # 向上翻页：取 before_id 之前最近的 N 条，再翻回升序
            rows = list(
                (
                    await self.session.execute(
                        stmt.where(MessageRow.id < before_id)
                        .order_by(MessageRow.id.desc())
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )[::-1]
        else:
            # 首次进入：要的是「最近 N 条」，不是最早的 N 条
            rows = list(
                (
                    await self.session.execute(
                        stmt.order_by(MessageRow.id.desc()).limit(limit)
                    )
                )
                .scalars()
                .all()
            )[::-1]
        return await self._with_replies(rows)

    async def get_message(self, *, room_id: int, message_id: int) -> RoomMessage | None:
        row = (
            await self.session.execute(
                select(MessageRow)
                .where(MessageRow.id == message_id)
                .where(MessageRow.room_id == room_id)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        return (await self._with_replies([row]))[0]

    async def _with_replies(self, rows: list[MessageRow]) -> list[RoomMessage]:
        """批量取引用目标，避免每条消息一次查询。"""
        ids = {r.reply_to_id for r in rows if r.reply_to_id}
        snapshots: dict[int, ReplySnapshot] = {}
        if ids:
            targets = (
                (
                    await self.session.execute(
                        select(MessageRow).where(MessageRow.id.in_(ids))
                    )
                )
                .scalars()
                .all()
            )
            for t in targets:
                snapshots[t.id] = ReplySnapshot(
                    id=t.id,
                    sender=RoomSender(t.sender_type),
                    sender_id=t.sender_id,
                    sender_name="",
                    content=(t.content or "")[:200],
                    recalled=t.recalled_at is not None,
                )
        files: dict[int, list[RoomAttachment]] = {}
        if rows:
            found = (
                (
                    await self.session.execute(
                        select(AttachmentRow)
                        .where(AttachmentRow.message_id.in_([r.id for r in rows]))
                        .order_by(AttachmentRow.id.asc())
                    )
                )
                .scalars()
                .all()
            )
            for item in found:
                files.setdefault(item.message_id, []).append(_attachment(item))
        return [
            _message(
                row,
                snapshots.get(row.reply_to_id) if row.reply_to_id else None,
                files.get(row.id),
            )
            for row in rows
        ]

    async def recent_messages(self, *, room_id: int, limit: int = 10) -> list[RoomMessage]:
        rows = (
            (
                await self.session.execute(
                    select(MessageRow)
                    .where(MessageRow.room_id == room_id)
                    .where(MessageRow.recalled_at.is_(None))
                    .where(_not_activity())
                    .order_by(MessageRow.id.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        return [_message(row) for row in reversed(rows)]

    # -- 附件 -------------------------------------------------------------

    async def lock_storage_keys(self, keys: list[str]) -> None:
        """发消息侧锁住附件 key 到本事务 commit，与孤儿清理互斥（`shared/infra/advisory.py`）。"""
        await lock_attachment_keys(self.session, keys)

    async def add_attachments(
        self, *, message_id: int, items: list[dict]
    ) -> list[RoomAttachment]:
        rows = [
            AttachmentRow(
                message_id=message_id,
                kind=str(item.get("kind") or "file"),
                name=str(item.get("name") or "附件")[:200],
                size_bytes=int(item.get("size_bytes") or 0),
                mime=str(item.get("mime") or "application/octet-stream")[:120],
                storage_key=str(item["storage_key"]),
            )
            for item in items
        ]
        if not rows:
            return []
        self.session.add_all(rows)
        await self.session.flush()
        return [_attachment(row) for row in rows]

    async def message_attachments(
        self, *, message_ids: list[int]
    ) -> dict[int, list[RoomAttachment]]:
        if not message_ids:
            return {}
        found = (
            (
                await self.session.execute(
                    select(AttachmentRow)
                    .where(AttachmentRow.message_id.in_(message_ids))
                    .order_by(AttachmentRow.id.asc())
                )
            )
            .scalars()
            .all()
        )
        bucket: dict[int, list[RoomAttachment]] = {}
        for row in found:
            bucket.setdefault(row.message_id, []).append(_attachment(row))
        return bucket

    async def get_attachment(self, *, attachment_id: int) -> RoomAttachment | None:
        row = (
            await self.session.execute(
                select(AttachmentRow).where(AttachmentRow.id == attachment_id)
            )
        ).scalar_one_or_none()
        return _attachment(row) if row is not None else None

    async def find_message_by_dedupe(
        self, *, room_id: int, dedupe_key: str
    ) -> RoomMessage | None:
        row = (
            await self.session.execute(
                select(MessageRow)
                .where(MessageRow.room_id == room_id)
                .where(MessageRow.meta["dedupe_key"].astext == dedupe_key)
                .order_by(MessageRow.id.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        return (await self._with_replies([row]))[0]

    async def append_message(
        self,
        *,
        room_id: int,
        sender: RoomSender | str,
        sender_id: UUID | None,
        content: str,
        batch_id: str | None = None,
        meta: dict | None = None,
        dedupe_key: str | None = None,
        reply_to_id: int | None = None,
        mentions: list[UUID] | None = None,
    ) -> RoomMessage:
        payload = dict(meta or {})
        if batch_id:
            payload["batch_id"] = batch_id
        if dedupe_key:
            payload["dedupe_key"] = dedupe_key
            existing = await self.find_message_by_dedupe(room_id=room_id, dedupe_key=dedupe_key)
            if existing is not None:
                return replace(existing, deduped=True)
        row = MessageRow(
            room_id=room_id,
            sender_type=RoomSender(sender).value,
            sender_id=sender_id,
            content=content,
            reply_to_id=reply_to_id,
            mentions=[str(a) for a in mentions or []],
            meta=payload,
        )
        if dedupe_key is None:
            self.session.add(row)
            await self.session.flush()
            return _message(row)
        # 并发兜底（审计 P1-1）：上面的查重是 check-then-insert，挡不住两个事务同时
        # 查不到；`ux_chat_room_message_dedupe` 是最终裁判。SAVEPOINT 包住 flush——
        # 撞索引只回滚这一条插入，外层事务（同 session 的其它写入）不会进入 aborted。
        try:
            async with self.session.begin_nested():
                self.session.add(row)
        except IntegrityError:
            if row in self.session:
                self.session.expunge(row)
            existing = await self.find_message_by_dedupe(
                room_id=room_id, dedupe_key=dedupe_key
            )
            if existing is None:
                raise
            return replace(existing, deduped=True)
        return _message(row)

    async def touch_room(
        self,
        *,
        room_id: int,
        message_id: int,
        preview: str,
        at: datetime | None = None,
    ) -> None:
        await self.session.execute(
            update(RoomRow)
            .where(RoomRow.id == room_id)
            .values(
                last_message_at=at or _now(),
                last_message_preview=preview[:80],
            )
        )

    async def set_read_cursor(self, *, room_id: int, seq: int) -> None:
        await self.session.execute(
            update(RoomRow)
            .where(RoomRow.id == room_id)
            .values(
                owner_last_read_seq=func.greatest(
                    RoomRow.owner_last_read_seq, int(seq)
                )
            )
        )

    async def update_message_content(
        self, *, room_id: int, message_id: int, content: str
    ) -> bool:
        """同步编辑群聊源消息正文；只在本房间内命中。"""
        result = await self.session.execute(
            update(MessageRow)
            .where(MessageRow.id == message_id)
            .where(MessageRow.room_id == room_id)
            .where(MessageRow.sender_type == RoomSender.USER.value)
            .values(content=content)
        )
        return bool(result.rowcount)

    async def recall_message(
        self,
        *,
        room_id: int,
        message_id: int,
        at: datetime,
        recalled_by: str,
        recalled_reason: str | None = None,
    ) -> None:
        await self.session.execute(
            update(MessageRow)
            .where(MessageRow.id == message_id)
            .where(MessageRow.room_id == room_id)
            .values(recalled_at=at, recalled_by=recalled_by, recalled_reason=recalled_reason)
        )

    async def cancel_undispatched_room_queue_items(
        self, *, room_id: int, message_id: int, at: datetime
    ) -> list[int]:
        """撤回群消息时软取消各成员仍未派发的房间队列项；claimed/sent 不动。"""
        rows = (
            await self.session.execute(
                update(ChatQueueItemRow)
                .where(
                    ChatQueueItemRow.room_id == room_id,
                    ChatQueueItemRow.room_message_id == message_id,
                    ChatQueueItemRow.status.in_(
                        (
                            ChatQueueStatus.QUEUED.value,
                            ChatQueueStatus.FAILED.value,
                        )
                    ),
                )
                .values(
                    status=ChatQueueStatus.CANCELLED.value,
                    cancelled_at=at,
                    updated_at=at,
                    version=ChatQueueItemRow.version + 1,
                )
                .returning(ChatQueueItemRow.id)
            )
        ).scalars()
        return [int(item) for item in rows]
