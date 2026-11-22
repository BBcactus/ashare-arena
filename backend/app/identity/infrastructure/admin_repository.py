"""`AdminRepositoryPort` 的 PostgreSQL 实现。"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.domain.admin import (
    SUPER_ADMIN_ROLE,
    AdminRole,
    AdminSession,
    AdminStatus,
    AdminUser,
)
from app.identity.infrastructure.models import (
    AdminRole as AdminRoleRow,
)
from app.identity.infrastructure.models import (
    AdminSession as AdminSessionRow,
)
from app.identity.infrastructure.models import (
    AdminUser as AdminUserRow,
)


def _as_uuid(raw: str | uuid.UUID) -> uuid.UUID | None:
    if isinstance(raw, uuid.UUID):
        return raw
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError):
        return None


def _role(row: AdminRoleRow) -> AdminRole:
    return AdminRole(
        name=row.name,
        description=row.description,
        permissions=tuple(row.permissions or ()),
    )


def _user(row: AdminUserRow) -> AdminUser:
    return AdminUser(
        id=str(row.id),
        username=row.username,
        display_name=row.display_name,
        role=row.role,
        status=AdminStatus(row.status),
        failed_attempts=int(row.failed_attempts),
        locked_until=row.locked_until,
        must_change_password=bool(row.must_change_password),
        last_login_at=row.last_login_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        password_hash=row.password_hash,
    )


def _session(row: AdminSessionRow) -> AdminSession:
    return AdminSession(
        id=str(row.id),
        admin_user_id=str(row.admin_user_id),
        ip=row.ip,
        user_agent=row.user_agent,
        expires_at=row.expires_at,
        idle_expires_at=row.idle_expires_at,
        revoked_at=row.revoked_at,
        created_at=row.created_at,
    )


class SqlAdminRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def commit(self) -> None:
        await self.session.commit()

    # -- 角色 -------------------------------------------------------------

    async def get_role(self, name: str) -> AdminRole | None:
        row = await self.session.get(AdminRoleRow, name)
        return _role(row) if row is not None else None

    async def list_roles(self) -> list[AdminRole]:
        rows = (
            await self.session.execute(select(AdminRoleRow).order_by(AdminRoleRow.name))
        ).scalars()
        return [_role(row) for row in rows]

    # -- 账号 -------------------------------------------------------------

    async def create_user(
        self,
        *,
        username: str,
        password_hash: str,
        role: str,
        display_name: str | None,
        must_change_password: bool,
    ) -> AdminUser:
        row = AdminUserRow(
            username=username,
            password_hash=password_hash,
            role=role,
            display_name=display_name,
            status=AdminStatus.ACTIVE.value,
            must_change_password=must_change_password,
        )
        self.session.add(row)
        await self.session.flush()
        return _user(row)

    async def get_user(self, user_id: str) -> AdminUser | None:
        uid = _as_uuid(user_id)
        if uid is None:
            return None
        row = await self.session.get(AdminUserRow, uid)
        return _user(row) if row is not None else None

    async def get_user_by_username(self, username: str) -> AdminUser | None:
        stmt = select(AdminUserRow).where(AdminUserRow.username == username)
        row = (await self.session.execute(stmt)).scalars().first()
        return _user(row) if row is not None else None

    async def list_users(self) -> list[AdminUser]:
        rows = (
            await self.session.execute(select(AdminUserRow).order_by(AdminUserRow.created_at))
        ).scalars()
        return [_user(row) for row in rows]

    async def count_users(self) -> int:
        return int(
            (await self.session.execute(select(func.count()).select_from(AdminUserRow))).scalar()
            or 0
        )

    async def count_active_super_admins(self) -> int:
        """启用中的超管数量：删除 / 降级 / 禁用前用它判断「是不是最后一个」。"""
        stmt = (
            select(func.count())
            .select_from(AdminUserRow)
            .where(
                AdminUserRow.role == SUPER_ADMIN_ROLE,
                AdminUserRow.status == AdminStatus.ACTIVE.value,
            )
        )
        return int((await self.session.execute(stmt)).scalar() or 0)

    async def update_user(
        self,
        user_id: str,
        *,
        display_name: str | None = None,
        role: str | None = None,
        status: str | None = None,
    ) -> AdminUser | None:
        """None 表示该字段不改；返回更新后的账号，账号不存在返回 None。"""
        uid = _as_uuid(user_id)
        if uid is None:
            return None
        row = await self.session.get(AdminUserRow, uid)
        if row is None:
            return None
        if display_name is not None:
            row.display_name = display_name
        if role is not None:
            row.role = role
        if status is not None:
            row.status = status
        await self.session.flush()
        # onupdate=now() 由数据库写回，刷新一次让 updated_at 与库一致
        await self.session.refresh(row)
        return _user(row)

    async def delete_user(self, user_id: str) -> bool:
        """真删（admin_session 由外键 ON DELETE CASCADE 一起清），不存在返回 False。"""
        uid = _as_uuid(user_id)
        if uid is None:
            return False
        row = await self.session.get(AdminUserRow, uid)
        if row is None:
            return False
        await self.session.delete(row)
        await self.session.flush()
        return True

    async def mark_login_failure(
        self,
        user_id: str,
        *,
        failed_attempts: int,
        locked_until: datetime | None,
    ) -> None:
        uid = _as_uuid(user_id)
        if uid is None:
            return
        await self.session.execute(
            update(AdminUserRow)
            .where(AdminUserRow.id == uid)
            .values(failed_attempts=failed_attempts, locked_until=locked_until)
        )

    async def mark_login_success(self, user_id: str, at: datetime) -> None:
        uid = _as_uuid(user_id)
        if uid is None:
            return
        await self.session.execute(
            update(AdminUserRow)
            .where(AdminUserRow.id == uid)
            .values(failed_attempts=0, locked_until=None, last_login_at=at)
        )

    async def update_password(
        self, user_id: str, *, password_hash: str, must_change_password: bool
    ) -> None:
        uid = _as_uuid(user_id)
        if uid is None:
            return
        await self.session.execute(
            update(AdminUserRow)
            .where(AdminUserRow.id == uid)
            .values(password_hash=password_hash, must_change_password=must_change_password)
        )

    # -- 会话 -------------------------------------------------------------

    async def create_session(
        self,
        *,
        admin_user_id: str,
        token_hash: str,
        ip: str | None,
        user_agent: str | None,
        expires_at: datetime,
        idle_expires_at: datetime,
    ) -> AdminSession:
        uid = _as_uuid(admin_user_id)
        if uid is None:
            raise ValueError("admin_user_id 非法")
        row = AdminSessionRow(
            admin_user_id=uid,
            token_hash=token_hash,
            ip=ip,
            user_agent=user_agent,
            expires_at=expires_at,
            idle_expires_at=idle_expires_at,
        )
        self.session.add(row)
        await self.session.flush()
        return _session(row)

    async def get_session(self, session_id: str) -> AdminSession | None:
        sid = _as_uuid(session_id)
        if sid is None:
            return None
        row = await self.session.get(AdminSessionRow, sid)
        return _session(row) if row is not None else None

    async def get_session_by_token_hash(self, token_hash: str) -> AdminSession | None:
        stmt = select(AdminSessionRow).where(AdminSessionRow.token_hash == token_hash)
        row = (await self.session.execute(stmt)).scalars().first()
        return _session(row) if row is not None else None

    async def touch_session(self, session_id: str, idle_expires_at: datetime) -> None:
        sid = _as_uuid(session_id)
        if sid is None:
            return
        await self.session.execute(
            update(AdminSessionRow)
            .where(AdminSessionRow.id == sid)
            .values(idle_expires_at=idle_expires_at)
        )

    async def revoke_session(self, session_id: str, at: datetime) -> None:
        sid = _as_uuid(session_id)
        if sid is None:
            return
        await self.session.execute(
            update(AdminSessionRow)
            .where(AdminSessionRow.id == sid, AdminSessionRow.revoked_at.is_(None))
            .values(revoked_at=at)
        )

    async def revoke_user_sessions(self, user_id: str, at: datetime) -> int:
        uid = _as_uuid(user_id)
        if uid is None:
            return 0
        result = await self.session.execute(
            update(AdminSessionRow)
            .where(
                AdminSessionRow.admin_user_id == uid,
                AdminSessionRow.revoked_at.is_(None),
            )
            .values(revoked_at=at)
        )
        return int(result.rowcount or 0)

    async def list_user_sessions(self, user_id: str) -> list[AdminSession]:
        uid = _as_uuid(user_id)
        if uid is None:
            return []
        rows = (
            await self.session.execute(
                select(AdminSessionRow)
                .where(AdminSessionRow.admin_user_id == uid)
                .order_by(AdminSessionRow.created_at.desc())
            )
        ).scalars()
        return [_session(row) for row in rows]
