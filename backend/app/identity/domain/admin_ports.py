"""管理后台的仓储端口（domain 层，零框架依赖）。"""
from __future__ import annotations

from datetime import datetime
from typing import Protocol

from app.identity.domain.admin import AdminRole, AdminSession, AdminUser


class AdminRepositoryPort(Protocol):
    # -- 角色 -------------------------------------------------------------

    async def get_role(self, name: str) -> AdminRole | None: ...

    async def list_roles(self) -> list[AdminRole]: ...

    # -- 账号 -------------------------------------------------------------

    async def create_user(
        self,
        *,
        username: str,
        password_hash: str,
        role: str,
        display_name: str | None,
        must_change_password: bool,
    ) -> AdminUser: ...

    async def get_user(self, user_id: str) -> AdminUser | None: ...

    async def get_user_by_username(self, username: str) -> AdminUser | None: ...

    async def list_users(self) -> list[AdminUser]: ...

    async def count_users(self) -> int: ...

    async def count_active_super_admins(self) -> int: ...

    async def update_user(
        self,
        user_id: str,
        *,
        display_name: str | None = None,
        role: str | None = None,
        status: str | None = None,
    ) -> AdminUser | None: ...

    async def delete_user(self, user_id: str) -> bool: ...

    async def mark_login_failure(
        self,
        user_id: str,
        *,
        failed_attempts: int,
        locked_until: datetime | None,
    ) -> None: ...

    async def mark_login_success(self, user_id: str, at: datetime) -> None: ...

    async def update_password(
        self, user_id: str, *, password_hash: str, must_change_password: bool
    ) -> None: ...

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
    ) -> AdminSession: ...

    async def get_session(self, session_id: str) -> AdminSession | None: ...

    async def get_session_by_token_hash(self, token_hash: str) -> AdminSession | None: ...

    async def touch_session(self, session_id: str, idle_expires_at: datetime) -> None: ...

    async def revoke_session(self, session_id: str, at: datetime) -> None: ...

    async def revoke_user_sessions(self, user_id: str, at: datetime) -> int: ...

    async def list_user_sessions(self, user_id: str) -> list[AdminSession]: ...

    async def commit(self) -> None: ...
