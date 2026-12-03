from uuid import UUID

from sqlalchemy import func, or_, select

from app.agent.application.watchlist import _item
from app.agent.infrastructure.models import WatchItem
from app.agent.infrastructure.sql_repository import _watch
from app.shared.kernel.errors import Conflict, Forbidden, NotFound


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

    async def personal_items(self):
        rows = (
            (
                await self.session.execute(
                    select(WatchItem)
                    .where(WatchItem.owner_user_id == self.user_id, WatchItem.agent_id.is_(None))
                    .order_by(WatchItem.id.desc())
                )
            )
            .scalars()
            .all()
        )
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

    async def add(self, fields):
        count = await self.session.scalar(
            select(func.count())
            .select_from(WatchItem)
            .where(WatchItem.owner_user_id == self.user_id, WatchItem.agent_id.is_(None))
        )
        if count >= 200:
            raise Conflict("个人自选最多200只，请先删除部分股票", code="watch.full")
        existing = await self.session.scalar(
            select(WatchItem.id).where(
                WatchItem.owner_user_id == self.user_id,
                WatchItem.agent_id.is_(None),
                WatchItem.code == fields["code"],
            )
        )
        if existing:
            raise Conflict("该股票已在我的自选中", code="watch.duplicate")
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
