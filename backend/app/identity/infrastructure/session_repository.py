"""`UserSessionPort` 的 PostgreSQL 实现（item 224，`docs/security.md` §一）。

只实现端口、不写业务判断（轮换/重用检测的编排在
`app/identity/application/user_sessions.py`）。所有写操作**不 commit**，
随调用方事务提交——撤销、审计、水位推进必须同事务落地。
"""
from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.domain.session import SessionRevokeReason, UserSession
from app.identity.infrastructure.models import UserSession as UserSessionRow


def _to_domain(row: UserSessionRow) -> UserSession:
    return UserSession(
        id=row.id,
        user_id=row.user_id,
        family_id=row.family_id,
        created_at=row.created_at,
        expires_at=row.expires_at,
        revoked_at=row.revoked_at,
        revoke_reason=row.revoke_reason,
        last_used_at=row.last_used_at,
        device_label=row.device_label,
        ip_token=row.ip_token,
    )


class SqlUserSession:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        session_id: UUID,
        user_id: UUID,
        family_id: UUID,
        refresh_hash: str,
        expires_at: datetime,
        device_label: str,
        ip_token: str | None,
        now: datetime,
    ) -> None:
        self._session.add(
            UserSessionRow(
                id=session_id,
                user_id=user_id,
                family_id=family_id,
                refresh_hash=refresh_hash,
                device_label=device_label,
                ip_token=ip_token,
                created_at=now,
                last_used_at=now,
                expires_at=expires_at,
            )
        )
        await self._session.flush()

    async def get_by_jti(self, session_id: UUID) -> UserSession | None:
        row = (
            await self._session.execute(
                select(UserSessionRow).where(UserSessionRow.id == session_id)
            )
        ).scalar_one_or_none()
        return _to_domain(row) if row is not None else None

    async def get_by_refresh_hash(self, refresh_hash: str) -> UserSession | None:
        """同哈希理论上至多一行活票（部分唯一索引）；若历史里出现同哈希的已撤销行，
        优先返回未撤销的那条（`revoked_at IS NULL` 排前）。256-bit 随机值实际不会碰撞，
        这里只是让「查谁」有确定语义，不把并发/脏数据当成系统状态。"""
        row = (
            await self._session.execute(
                select(UserSessionRow)
                .where(UserSessionRow.refresh_hash == refresh_hash)
                .order_by(UserSessionRow.revoked_at.is_not(None))
                .limit(1)
            )
        ).scalar_one_or_none()
        return _to_domain(row) if row is not None else None

    async def mark_used(self, session_id: UUID, *, now: datetime) -> None:
        """记「这张旧票最后一次被出示」的时间（轮换/重用检测路径用，取证）。"""
        await self._session.execute(
            update(UserSessionRow)
            .where(UserSessionRow.id == session_id)
            .values(last_used_at=now)
        )

    async def revoke_by_id(
        self, session_id: UUID, *, reason: SessionRevokeReason, now: datetime
    ) -> bool:
        result = await self._session.execute(
            update(UserSessionRow)
            .where(
                UserSessionRow.id == session_id,
                UserSessionRow.revoked_at.is_(None),
            )
            .values(revoked_at=now, revoke_reason=reason.value)
        )
        return (result.rowcount or 0) > 0

    async def revoke_family(
        self, family_id: UUID, *, reason: SessionRevokeReason, now: datetime
    ) -> int:
        result = await self._session.execute(
            update(UserSessionRow)
            .where(
                UserSessionRow.family_id == family_id,
                UserSessionRow.revoked_at.is_(None),
            )
            .values(revoked_at=now, revoke_reason=reason.value)
        )
        return int(result.rowcount or 0)

    async def count_active_in_family(self, family_id: UUID, *, now: datetime) -> int:
        """族内活行数，口径与 `UserSession.active_at` 一致：未撤销且 refresh 未过期。"""
        result = await self._session.execute(
            select(func.count())
            .select_from(UserSessionRow)
            .where(
                UserSessionRow.family_id == family_id,
                UserSessionRow.revoked_at.is_(None),
                UserSessionRow.expires_at > now,
            )
        )
        return int(result.scalar_one())

    async def revoke_all_for_user(
        self, user_id: UUID, *, reason: SessionRevokeReason, now: datetime
    ) -> int:
        result = await self._session.execute(
            update(UserSessionRow)
            .where(
                UserSessionRow.user_id == user_id,
                UserSessionRow.revoked_at.is_(None),
            )
            .values(revoked_at=now, revoke_reason=reason.value)
        )
        return int(result.rowcount or 0)

    async def purge_expired(self, *, cutoff: datetime, batch_size: int) -> int:
        """单批删除 `expires_at < cutoff` 的行（保留期口径见 application 层）。

        候选按主键 `IN (SELECT ... LIMIT n)` 圈定，DELETE 有界、不持长锁；
        循环与封顶由调用方（`PurgeExpiredUserSessions`）决定。
        """
        candidate = (
            select(UserSessionRow.id)
            .where(UserSessionRow.expires_at < cutoff)
            .order_by(UserSessionRow.expires_at)
            .limit(batch_size)
        )
        result = await self._session.execute(
            delete(UserSessionRow).where(UserSessionRow.id.in_(candidate))
        )
        return int(result.rowcount or 0)

    async def commit(self) -> None:
        await self._session.commit()


__all__ = ["SqlUserSession"]
