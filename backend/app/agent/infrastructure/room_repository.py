"""`RoomRepositoryPort` 的 PostgreSQL 实现（群聊房间 + 成员 + 消息）。"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.models import ChatRoom, RoomMessage, RoomSender
from app.agent.infrastructure.models import ChatRoom as RoomRow
from app.agent.infrastructure.models import ChatRoomMember as MemberRow
from app.agent.infrastructure.models import ChatRoomMessage as MessageRow


def _room(row: RoomRow, agent_ids: list[int]) -> ChatRoom:
    return ChatRoom(
        id=row.id,
        owner_user_id=row.owner_user_id,
        name=row.name,
        kind=row.kind or "group",
        agent_ids=list(agent_ids),
        created_at=row.created_at,
    )


def _message(row: MessageRow) -> RoomMessage:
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
    )


class SqlRoomRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # -- 房间 -------------------------------------------------------------

    async def create_room(
        self, *, owner_user_id: int, name: str, agent_ids: list[int], kind: str = "group"
    ) -> ChatRoom:
        row = RoomRow(owner_user_id=owner_user_id, name=name, kind=kind)
        self.session.add(row)
        await self.session.flush()
        await self.add_members(room_id=row.id, agent_ids=agent_ids)
        return _room(row, agent_ids)

    async def list_rooms(self, *, owner_user_id: int) -> list[ChatRoom]:
        rows = (
            (
                await self.session.execute(
                    select(RoomRow)
                    .where(RoomRow.owner_user_id == owner_user_id)
                    .order_by(RoomRow.id.asc())
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return []
        member_rows = (
            await self.session.execute(
                select(MemberRow.room_id, MemberRow.agent_id)
                .where(MemberRow.room_id.in_([r.id for r in rows]))
                .order_by(MemberRow.agent_id.asc())
            )
        ).all()
        grouped: dict[int, list[int]] = {}
        for room_id, agent_id in member_rows:
            grouped.setdefault(room_id, []).append(agent_id)
        return [_room(row, grouped.get(row.id, [])) for row in rows]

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

    async def add_members(self, *, room_id: int, agent_ids: list[int]) -> None:
        if not agent_ids:
            return
        await self.session.execute(
            pg_insert(MemberRow)
            .values([{"room_id": room_id, "agent_id": agent_id} for agent_id in agent_ids])
            .on_conflict_do_nothing(index_elements=["room_id", "agent_id"])
        )

    # -- 消息 -------------------------------------------------------------

    async def list_messages(
        self, *, room_id: int, after_id: int | None = None, limit: int = 50
    ) -> list[RoomMessage]:
        stmt = select(MessageRow).where(MessageRow.room_id == room_id)
        if after_id is not None:
            stmt = stmt.where(MessageRow.id > after_id)
        rows = (
            (await self.session.execute(stmt.order_by(MessageRow.id.asc()).limit(limit)))
            .scalars()
            .all()
        )
        return [_message(row) for row in rows]

    async def recent_messages(self, *, room_id: int, limit: int = 10) -> list[RoomMessage]:
        rows = (
            (
                await self.session.execute(
                    select(MessageRow)
                    .where(MessageRow.room_id == room_id)
                    .order_by(MessageRow.id.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        return [_message(row) for row in reversed(rows)]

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
        return _message(row) if row is not None else None

    async def append_message(
        self,
        *,
        room_id: int,
        sender: RoomSender | str,
        sender_id: int,
        content: str,
        batch_id: str | None = None,
        meta: dict | None = None,
        dedupe_key: str | None = None,
    ) -> RoomMessage:
        payload = dict(meta or {})
        if batch_id:
            payload["batch_id"] = batch_id
        if dedupe_key:
            payload["dedupe_key"] = dedupe_key
            existing = await self.find_message_by_dedupe(room_id=room_id, dedupe_key=dedupe_key)
            if existing is not None:
                return existing
        row = MessageRow(
            room_id=room_id,
            sender_type=RoomSender(sender).value,
            sender_id=sender_id,
            content=content,
            meta=payload,
        )
        self.session.add(row)
        await self.session.flush()
        return _message(row)


def _now() -> datetime:  # pragma: no cover - 便于测试注入
    from datetime import UTC

    return datetime.now(UTC)
