from uuid import UUID

from sqlalchemy import delete, func, or_, select

from app.agent.application.watchlist import _item
from app.agent.infrastructure.models import WatchItem
from app.agent.infrastructure.sql_repository import _watch
from app.shared.kernel.errors import Conflict, Forbidden, NotFound
from app.shared.kernel.time import now_utc, to_utc


def payload(row, names):
    return {
        **_item(_watch(row)),
        "agent_id": str(row.agent_id) if row.agent_id else None,
        "agent_name": names.get(row.agent_id) if row.agent_id else None,
    }


class OwnerWatchRepository:
    def __init__(self, session, user_id: UUID, agents):
        self.session, self.user_id = session, user_id
        self.names = {agent.id: agent.name for agent in agents if agent.deleted_at is None}

    async def personal_items(self, *, include_expired: bool = False, at=None):
        moment = to_utc(at) if at is not None else now_utc()
        stmt = select(WatchItem).where(
            WatchItem.owner_user_id == self.user_id, WatchItem.agent_id.is_(None)
        )
        if not include_expired:
            stmt = stmt.where(
                or_(WatchItem.expires_at.is_(None), WatchItem.expires_at > moment)
            )
        rows = (await self.session.execute(stmt.order_by(WatchItem.id.desc()))).scalars().all()
        return [payload(row, self.names) for row in rows]

    async def owned(self, item_id):
        row = (
            await self.session.execute(
                select(WatchItem)
                .where(
                    WatchItem.id == item_id,
                    or_(
                        WatchItem.agent_id.in_(self.names),
                        (WatchItem.owner_user_id == self.user_id) & WatchItem.agent_id.is_(None),
                    ),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise NotFound("自选不存在", code="watch.not_found")
        return row

    async def add(self, fields, *, now=None):
        moment = to_utc(now) if now is not None else now_utc()
        active = or_(WatchItem.expires_at.is_(None), WatchItem.expires_at > moment)
        count = await self.session.scalar(
            select(func.count())
            .select_from(WatchItem)
            .where(
                WatchItem.owner_user_id == self.user_id,
                WatchItem.agent_id.is_(None),
                active,
            )
        )
        if count >= 200:
            raise Conflict("个人自选最多200只，请先删除部分股票", code="watch.full")
        existing = (
            await self.session.execute(
                select(WatchItem).where(
                    WatchItem.owner_user_id == self.user_id,
                    WatchItem.agent_id.is_(None),
                    WatchItem.code == fields["code"],
                )
            )
        ).scalars().first()
        if existing is not None:
            expired = existing.expires_at is not None and existing.expires_at <= moment
            if not expired:
                raise Conflict("该股票已在我的自选中", code="watch.duplicate")
            # 过期同码行先删再插（uq_watch_personal_owner_code 是唯一索引，过期不占位）
            await self.session.execute(delete(WatchItem).where(WatchItem.id == existing.id))
            await self.session.flush()
        row = WatchItem(owner_user_id=self.user_id, agent_id=None, source="user", **fields)
        self.session.add(row)
        await self.session.flush()
        return payload(row, self.names)

    async def patch(self, item_id, changes):
        row = await self.owned(item_id)
        if row.source == "agent":
            raise Forbidden("agent 自己添加的自选为只读", code="watch.read_only")
        if "agent_id" in changes:
            target = changes["agent_id"]
            if target is not None and target not in self.names:
                raise NotFound("agent 不存在", code="agent.not_owned")
            source = row.source if target is not None else "user"
            stmt = select(WatchItem.id).where(WatchItem.code == row.code, WatchItem.id != row.id)
            stmt = (
                stmt.where(WatchItem.agent_id == target, WatchItem.source == source)
                if target
                else stmt.where(
                    WatchItem.agent_id.is_(None), WatchItem.owner_user_id == self.user_id
                )
            )
            if await self.session.scalar(stmt):
                raise Conflict("目标自选已有该股票，请先处理重复项", code="watch.duplicate")
            row.agent_id = target
            row.owner_user_id = self.user_id
            row.source = source
        if "note" in changes:
            row.note = changes["note"].strip()
        await self.session.flush()
        return payload(row, self.names)

    async def remove(self, item_id):
        row = await self.owned(item_id)
        if row.source == "agent":
            raise Forbidden("agent 自己添加的自选为只读", code="watch.read_only")
        await self.session.delete(row)
        await self.session.flush()
