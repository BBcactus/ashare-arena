"""`ChannelPort` 的 PostgreSQL 实现：飞书入站的绑定 / 身份 / 归属查询。

跨域（`agent` / `chat_room` / `chat_room_member`）一律用只读 `table()` 投影，
不 import 别人的 ORM 模型——同 `repository.py` 与 `shared/events/infrastructure` 的口径。

只读：S2 不提供绑定配置接口（S3/S4 才有管理端），这里只需要「查得到」。
"""
from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import column, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from app.notification.domain.channels import ChannelBinding, ChannelIdentity
from app.notification.infrastructure.models import ChannelBindingRow, ChannelIdentityRow

# 只读投影：入站只关心「主人是谁」「在不在房间里」
_AGENT = table("agent", column("id"), column("owner_user_id"), column("deleted_at"))
_ROOM = table("chat_room", column("id"), column("owner_user_id"), column("archived_at"))
_ROOM_MEMBER = table("chat_room_member", column("room_id"), column("agent_id"))


def _binding(row: ChannelBindingRow) -> ChannelBinding:
    return ChannelBinding(
        id=row.id,
        owner_user_id=row.owner_user_id,
        channel=row.channel,
        external_type=row.external_type,
        external_id=row.external_id,
        target_kind=row.target_kind,
        target_id=row.target_id,
        direction=row.direction,
        enabled=bool(row.enabled),
        reply_mode=row.reply_mode or "mirror",
        notify=bool(row.notify),
        metadata=dict(row.metadata_ or {}),
    )


def _identity(row: ChannelIdentityRow) -> ChannelIdentity:
    return ChannelIdentity(
        external_user_id=row.external_user_id,
        user_id=row.user_id,
        trusted=bool(row.trusted),
        display_name=row.display_name,
    )


class SqlChannelRepository:
    """一个请求 / 一个事务一个实例（构造时注入 session）。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # -- 绑定 / 身份 -------------------------------------------------------

    async def bindings_for(
        self, *, channel: str, external_type: str, external_id: str
    ) -> list[ChannelBinding]:
        rows = (
            await self.session.execute(
                select(ChannelBindingRow)
                .where(
                    ChannelBindingRow.channel == channel,
                    ChannelBindingRow.external_type == external_type,
                    ChannelBindingRow.external_id == external_id,
                )
                .order_by(ChannelBindingRow.id)
            )
        ).scalars()
        return [_binding(row) for row in rows]

    async def outbound_binding(
        self, *, channel: str, target_kind: str, target_id: UUID
    ) -> ChannelBinding | None:
        """某个平台目标的激活出站绑定（`enabled` 且 direction 含 outbound）。

        部分唯一索引 `ux_channel_binding_active_outbound(target_kind,target_id)`
        保证至多一行；这里仍 `order_by(id).limit(1)`，让索引缺失时的脏数据不会
        把投递规划炸掉（取最早的一条，控制台能看到异常配置）。

        `target_id` 是文本列（跨域不建外键），UUID 统一 `str()` 比较——与
        `notification_binding` 同一口径。直接拿 UUID 对象比文本列时 asyncpg 会报
        `operator does not exist: text = uuid`（事故里飞书出站每 4 个请求挂 1 个）。
        """
        row = (
            await self.session.execute(
                select(ChannelBindingRow)
                .where(
                    ChannelBindingRow.channel == channel,
                    ChannelBindingRow.target_kind == target_kind,
                    ChannelBindingRow.target_id == str(target_id),
                    ChannelBindingRow.enabled.is_(True),
                    ChannelBindingRow.direction.in_(("outbound", "both")),
                )
                .order_by(ChannelBindingRow.id)
                .limit(1)
            )
        ).scalar_one_or_none()
        return _binding(row) if row is not None else None

    async def notification_binding(
        self, *, channel: str, user_id: UUID
    ) -> ChannelBinding | None:
        """该用户的激活通知绑定（设计 §4.8）。

        四个条件缺一不可：`external_type=user`（私聊而不是群）、`target_kind=user`
        （绑定到人）、`notify=true`（勾了「接收通知」）、`enabled=true` 且 direction
        含出站（没有被新 IM 休眠）。与 `outbound_binding` 共用
        `ux_channel_binding_active_outbound` 的部分唯一索引，至多一行。

        `target_id` 是文本列（跨域不建外键），UUID 统一 `str()` 比较；脏数据用
        `order_by(id).limit(1)` 兜底，不让派生炸掉通知链路。
        """
        row = (
            await self.session.execute(
                select(ChannelBindingRow)
                .where(
                    ChannelBindingRow.channel == channel,
                    ChannelBindingRow.external_type == "user",
                    ChannelBindingRow.target_kind == "user",
                    ChannelBindingRow.target_id == str(user_id),
                    ChannelBindingRow.notify.is_(True),
                    ChannelBindingRow.enabled.is_(True),
                    ChannelBindingRow.direction.in_(("outbound", "both")),
                )
                .order_by(ChannelBindingRow.id)
                .limit(1)
            )
        ).scalar_one_or_none()
        return _binding(row) if row is not None else None

    async def identity_for(
        self, *, channel: str, external_user_id: str
    ) -> ChannelIdentity | None:
        row = (
            await self.session.execute(
                select(ChannelIdentityRow).where(
                    ChannelIdentityRow.channel == channel,
                    ChannelIdentityRow.external_user_id == external_user_id,
                )
            )
        ).scalar_one_or_none()
        return _identity(row) if row is not None else None

    async def identities_for(
        self, *, channel: str, external_user_ids: Sequence[str]
    ) -> dict[str, ChannelIdentity]:
        wanted = [external_id for external_id in external_user_ids if external_id]
        if not wanted:
            return {}
        rows = (
            await self.session.execute(
                select(ChannelIdentityRow).where(
                    ChannelIdentityRow.channel == channel,
                    ChannelIdentityRow.external_user_id.in_(wanted),
                )
            )
        ).scalars()
        return {row.external_user_id: _identity(row) for row in rows}

    # -- 目标归属（防绑定被改后越权）--------------------------------------

    async def agent_owner(self, agent_id: UUID) -> UUID | None:
        row = (
            await self.session.execute(
                select(_AGENT.c.owner_user_id).where(
                    _AGENT.c.id == agent_id, _AGENT.c.deleted_at.is_(None)
                )
            )
        ).first()
        return row[0] if row is not None else None

    async def room_owner(self, room_id: int) -> UUID | None:
        row = (
            await self.session.execute(
                select(_ROOM.c.owner_user_id).where(
                    _ROOM.c.id == room_id, _ROOM.c.archived_at.is_(None)
                )
            )
        ).first()
        return row[0] if row is not None else None

    async def room_agent_ids(self, room_id: int) -> list[UUID]:
        rows = (
            await self.session.execute(
                select(_ROOM_MEMBER.c.agent_id)
                .where(_ROOM_MEMBER.c.room_id == room_id)
                .order_by(_ROOM_MEMBER.c.agent_id)
            )
        ).scalars()
        return list(rows)

    async def agents_owned_in_room(
        self, *, room_id: int, user_ids: Sequence[UUID]
    ) -> list[UUID]:
        wanted = [user_id for user_id in user_ids if user_id is not None]
        if not wanted:
            return []
        rows = (
            await self.session.execute(
                select(_AGENT.c.id)
                .join(_ROOM_MEMBER, _ROOM_MEMBER.c.agent_id == _AGENT.c.id)
                .where(
                    _ROOM_MEMBER.c.room_id == room_id,
                    _AGENT.c.owner_user_id.in_(wanted),
                    _AGENT.c.deleted_at.is_(None),
                )
                .order_by(_AGENT.c.id)
            )
        ).scalars()
        return list(rows)
