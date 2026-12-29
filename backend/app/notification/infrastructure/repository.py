"""`NotificationPort` 的 PostgreSQL 实现。只做行 ↔ 领域对象搬运。

跨域查询（`agent` / `capital_account` / `agent_account_binding`）用只读 `table()`
投影，不 import 别人的 ORM 模型——同 `shared/events/infrastructure/sql_store.py`
的 `_AGENT_IDS` 口径，避免领域之间在代码层咬死。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import column, func, select, table, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.notification.domain.models import AgentContact, Notification
from app.notification.infrastructure.models import NotificationRow

# 只读投影：分发只需要「谁的主人是谁」和「这个账户现在谁在用」
_AGENT = table(
    "agent", column("id"), column("name"), column("owner_user_id")
)
_ACCOUNT = table("capital_account", column("id"), column("owner_agent_id"))
_BINDING = table(
    "agent_account_binding",
    column("account_id"),
    column("agent_id"),
    column("is_default"),
    column("revoked_at"),
)
# 管理端列表要把 `recipient_user_id` 翻成用户名；运营告警要筛 active 收件人。
# 只读投影，不 import identity 的 ORM
_USER = table("user_account", column("id"), column("username"), column("status"))


def _notification(row: NotificationRow) -> Notification:
    return Notification(
        id=row.id,
        recipient_user_id=row.recipient_user_id,
        kind=row.kind,
        severity=int(row.severity),
        channel=row.channel,
        title=row.title,
        body=row.body,
        payload=dict(row.payload or {}),
        event_id=row.event_id,
        dedupe_key=row.dedupe_key,
        read_at=row.read_at,
        created_at=row.created_at,
    )


class SqlNotificationRepository:
    """一个请求 / 一个事务一个实例（构造时注入 session）。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # -- 写 ---------------------------------------------------------------

    async def add(self, notification: Notification) -> Notification | None:
        values = {
            "recipient_user_id": notification.recipient_user_id,
            "kind": notification.kind,
            "severity": int(notification.severity),
            "channel": notification.channel,
            "title": notification.title,
            "body": notification.body,
            "payload": notification.payload,
            "event_id": notification.event_id,
            "dedupe_key": notification.dedupe_key,
        }
        if notification.dedupe_key is None:
            # 没有幂等键：部分唯一索引不覆盖 NULL，普通插入即可
            stmt = (
                pg_insert(NotificationRow)
                .values(**values)
                .returning(NotificationRow.id, NotificationRow.created_at)
            )
        else:
            stmt = (
                pg_insert(NotificationRow)
                .values(**values)
                .on_conflict_do_nothing(
                    index_elements=["recipient_user_id", "dedupe_key"],
                    index_where=NotificationRow.dedupe_key.is_not(None),
                )
                .returning(NotificationRow.id, NotificationRow.created_at)
            )
        row = (await self.session.execute(stmt)).one_or_none()
        if row is None:
            # 同一 dedupe_key 已经发过（事件重放）：视为成功，不再产生第二条
            return None
        return replace(notification, id=row.id, created_at=row.created_at)

    async def mark_read(
        self, user_id: UUID, notification_id: int, *, now: datetime
    ) -> Notification | None:
        updated = await self.session.execute(
            update(NotificationRow)
            .where(
                NotificationRow.id == notification_id,
                NotificationRow.recipient_user_id == user_id,
                NotificationRow.read_at.is_(None),
            )
            .values(read_at=now)
            .returning(NotificationRow.id)
        )
        if updated.scalar_one_or_none() is None:
            # 没更新到：要么已读（幂等返回原行），要么不存在 / 不是他的（返回 None）
            row = (
                await self.session.execute(
                    select(NotificationRow).where(
                        NotificationRow.id == notification_id,
                        NotificationRow.recipient_user_id == user_id,
                    )
                )
            ).scalar_one_or_none()
            return _notification(row) if row is not None else None
        row = (
            await self.session.execute(
                select(NotificationRow).where(NotificationRow.id == notification_id)
            )
        ).scalar_one()
        return _notification(row)

    async def mark_all_read(self, user_id: UUID, *, now: datetime) -> int:
        result = await self.session.execute(
            update(NotificationRow)
            .where(
                NotificationRow.recipient_user_id == user_id,
                NotificationRow.read_at.is_(None),
            )
            .values(read_at=now)
        )
        return int(result.rowcount or 0)

    # -- 读 ---------------------------------------------------------------

    def _filters(
        self,
        user_id: UUID,
        *,
        unread_only: bool,
        kind: str | None,
    ) -> list:
        clauses = [NotificationRow.recipient_user_id == user_id]
        if unread_only:
            clauses.append(NotificationRow.read_at.is_(None))
        if kind:
            clauses.append(NotificationRow.kind == kind)
        return clauses

    async def list_for_user(
        self,
        user_id: UUID,
        *,
        unread_only: bool = False,
        kind: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Notification], int]:
        clauses = self._filters(user_id, unread_only=unread_only, kind=kind)
        total = (
            await self.session.execute(
                select(func.count()).select_from(NotificationRow).where(*clauses)
            )
        ).scalar_one()
        rows = (
            await self.session.execute(
                select(NotificationRow)
                .where(*clauses)
                .order_by(NotificationRow.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).scalars()
        return [_notification(row) for row in rows], int(total)

    async def unread_counts(self, user_id: UUID) -> dict[int, int]:
        rows = await self.session.execute(
            select(NotificationRow.severity, func.count())
            .where(
                NotificationRow.recipient_user_id == user_id,
                NotificationRow.read_at.is_(None),
            )
            .group_by(NotificationRow.severity)
        )
        return {int(severity): int(count) for severity, count in rows.all()}

    # -- 分发用 -----------------------------------------------------------

    async def agent_contact(self, agent_id: UUID) -> AgentContact | None:
        row = (
            await self.session.execute(
                select(_AGENT.c.id, _AGENT.c.name, _AGENT.c.owner_user_id).where(
                    _AGENT.c.id == agent_id
                )
            )
        ).one_or_none()
        if row is None:
            return None
        return AgentContact(
            agent_id=row.id,
            name=row.name or f"agent#{row.id}",
            owner_user_id=row.owner_user_id,
        )

    async def active_user_ids(self) -> list[UUID]:
        rows = await self.session.execute(
            select(_USER.c.id).where(_USER.c.status == "active").order_by(_USER.c.id)
        )
        return [row[0] for row in rows.all()]

    async def agent_id_for_account(self, account_id: UUID) -> UUID | None:
        owner = (
            await self.session.execute(
                select(_ACCOUNT.c.owner_agent_id).where(_ACCOUNT.c.id == account_id)
            )
        ).scalar_one_or_none()
        if owner is not None:
            return owner
        bound = (
            await self.session.execute(
                select(_BINDING.c.agent_id)
                .where(
                    _BINDING.c.account_id == account_id,
                    _BINDING.c.revoked_at.is_(None),
                )
                .order_by(_BINDING.c.is_default.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        return bound

    # -- 管理端 -----------------------------------------------------------

    @staticmethod
    def _admin_clauses(
        *,
        recipient_user_id: UUID | None,
        kind: str | None,
        severity: int | None,
        read: bool | None,
        channel: str | None,
        since: datetime | None,
        until: datetime | None,
    ) -> list:
        """管理端过滤条件：列表与统计共用一份，避免 count 与数据页条件漂移。"""
        clauses = []
        if recipient_user_id is not None:
            clauses.append(NotificationRow.recipient_user_id == recipient_user_id)
        if kind:
            clauses.append(NotificationRow.kind == kind)
        if severity is not None:
            clauses.append(NotificationRow.severity == severity)
        if read is True:
            clauses.append(NotificationRow.read_at.is_not(None))
        elif read is False:
            clauses.append(NotificationRow.read_at.is_(None))
        if channel:
            clauses.append(NotificationRow.channel == channel)
        if since is not None:
            clauses.append(NotificationRow.created_at >= since)
        if until is not None:
            clauses.append(NotificationRow.created_at <= until)
        return clauses

    async def list_admin(
        self,
        *,
        recipient_user_id: UUID | None = None,
        kind: str | None = None,
        severity: int | None = None,
        read: bool | None = None,
        channel: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[Notification], int]:
        clauses = self._admin_clauses(
            recipient_user_id=recipient_user_id,
            kind=kind,
            severity=severity,
            read=read,
            channel=channel,
            since=since,
            until=until,
        )
        total = (
            await self.session.execute(
                select(func.count()).select_from(NotificationRow).where(*clauses)
            )
        ).scalar_one()
        rows = (
            await self.session.execute(
                select(NotificationRow)
                .where(*clauses)
                .order_by(NotificationRow.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).scalars()
        return [_notification(row) for row in rows], int(total)

    async def admin_stats(
        self,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> dict[str, Any]:
        clauses = self._admin_clauses(
            recipient_user_id=None,
            kind=None,
            severity=None,
            read=None,
            channel=None,
            since=since,
            until=until,
        )
        total = int(
            (
                await self.session.execute(
                    select(func.count()).select_from(NotificationRow).where(*clauses)
                )
            ).scalar_one()
        )
        unread = int(
            (
                await self.session.execute(
                    select(func.count())
                    .select_from(NotificationRow)
                    .where(*clauses, NotificationRow.read_at.is_(None))
                )
            ).scalar_one()
        )

        async def grouped(column: Any) -> dict[str, int]:
            rows = await self.session.execute(
                select(column, func.count())
                .where(*clauses)
                .group_by(column)
                .order_by(column)
            )
            return {str(key): int(count) for key, count in rows.all()}

        return {
            "total": total,
            "unread": unread,
            "by_kind": await grouped(NotificationRow.kind),
            "by_severity": await grouped(NotificationRow.severity),
            "by_channel": await grouped(NotificationRow.channel),
        }

    async def usernames(self, user_ids: Sequence[UUID]) -> dict[UUID, str]:
        ids = set(user_ids)
        if not ids:
            return {}
        rows = await self.session.execute(
            select(_USER.c.id, _USER.c.username).where(_USER.c.id.in_(ids))
        )
        return {row.id: str(row.username) for row in rows.all()}

    async def user_id_for_username(self, username: str) -> UUID | None:
        found = (
            await self.session.execute(
                select(_USER.c.id).where(_USER.c.username == username).limit(1)
            )
        ).scalar_one_or_none()
        return int(found) if found is not None else None
