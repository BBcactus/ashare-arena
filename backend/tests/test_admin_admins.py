"""管理员账号管理单测（`docs/admin-console.md` §3.9）。

重点在两条硬约束与「重置密码」的副作用：不能删自己、不能把最后一个启用中的超管
删掉 / 降级 / 禁用；重置后必须强制改密并踢掉旧会话。
不连库：内存版 `FakeAdminRepo` 只实现本片用例用到的方法。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from app.identity.api.admin_admin_routes import admin_payload
from app.identity.application.admin_accounts import (
    DeleteAdmin,
    ForceLogoutAdmin,
    ListAdmins,
    ResetAdminPassword,
    UpdateAdmin,
)
from app.identity.application.admin_auth import AdminAuthPolicy, hash_password, verify_password
from app.identity.domain.admin import AdminRole, AdminSession, AdminStatus, AdminUser
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.time import now_utc


class FakeAdminRepo:
    def __init__(self) -> None:
        self.roles: dict[str, AdminRole] = {
            "super_admin": AdminRole("super_admin", "全权", ("*",)),
            "operator": AdminRole("operator", "运营", ("agent:agent:read",)),
        }
        self.users: dict[str, AdminUser] = {}
        self.sessions: dict[str, AdminSession] = {}
        self.commits = 0

    def seed(
        self,
        user_id: str,
        username: str,
        *,
        role: str = "super_admin",
        status: AdminStatus = AdminStatus.ACTIVE,
        display_name: str | None = None,
    ) -> AdminUser:
        user = AdminUser(
            id=user_id,
            username=username,
            display_name=display_name,
            role=role,
            status=status,
            failed_attempts=0,
            locked_until=None,
            must_change_password=False,
            last_login_at=None,
            password_hash=hash_password("old-password-123"),
            created_at=now_utc() - timedelta(days=3),
        )
        self.users[user.id] = user
        return user

    def add_session(self, session_id: str, user_id: str, *, revoked: bool = False) -> None:
        now = now_utc()
        self.sessions[session_id] = AdminSession(
            id=session_id,
            admin_user_id=user_id,
            ip="127.0.0.1",
            user_agent="pytest",
            expires_at=now + timedelta(hours=8),
            idle_expires_at=now + timedelta(minutes=30),
            revoked_at=now if revoked else None,
        )

    async def commit(self) -> None:
        self.commits += 1

    async def get_role(self, name: str) -> AdminRole | None:
        return self.roles.get(name)

    async def list_roles(self) -> list[AdminRole]:
        return list(self.roles.values())

    async def get_user(self, user_id: str) -> AdminUser | None:
        return self.users.get(user_id)

    async def list_users(self) -> list[AdminUser]:
        return list(self.users.values())

    async def count_active_super_admins(self) -> int:
        return sum(
            1
            for user in self.users.values()
            if user.role == "super_admin" and user.status == AdminStatus.ACTIVE
        )

    async def update_user(
        self,
        user_id: str,
        *,
        display_name: str | None = None,
        role: str | None = None,
        status: str | None = None,
    ) -> AdminUser | None:
        user = self.users.get(user_id)
        if user is None:
            return None
        fields: dict[str, object] = {}
        if display_name is not None:
            fields["display_name"] = display_name
        if role is not None:
            fields["role"] = role
        if status is not None:
            fields["status"] = AdminStatus(status)
        updated = replace(user, **fields)
        self.users[user_id] = updated
        return updated

    async def delete_user(self, user_id: str) -> bool:
        if user_id not in self.users:
            return False
        del self.users[user_id]
        return True

    async def update_password(
        self, user_id: str, *, password_hash: str, must_change_password: bool
    ) -> None:
        self.users[user_id] = replace(
            self.users[user_id],
            password_hash=password_hash,
            must_change_password=must_change_password,
        )

    async def revoke_user_sessions(self, user_id: str, at) -> int:
        count = 0
        for session_id, session in list(self.sessions.items()):
            if session.admin_user_id == user_id and session.revoked_at is None:
                self.sessions[session_id] = replace(session, revoked_at=at)
                count += 1
        return count


async def test_list_returns_all_and_payload_hides_password_hash() -> None:
    repo = FakeAdminRepo()
    repo.seed("u1", "root")
    repo.seed("u2", "ops", role="operator")

    users = await ListAdmins(repo).execute()
    assert {user.username for user in users} == {"root", "ops"}
    assert all(user.password_hash == "" for user in users)
    payload = admin_payload(users[0], repo.roles)
    assert "password_hash" not in payload
    assert payload["role_description"] == "全权"


async def test_delete_self_rejected() -> None:
    repo = FakeAdminRepo()
    repo.seed("u1", "root")
    repo.seed("u2", "root2")

    with pytest.raises(Conflict) as info:
        await DeleteAdmin(repo).execute(actor_id="u1", user_id="u1")
    assert info.value.code == "admin.cannot_delete_self"
    assert "u1" in repo.users


async def test_delete_last_active_super_admin_rejected() -> None:
    repo = FakeAdminRepo()
    repo.seed("u1", "root")
    repo.seed("u2", "ops", role="operator")

    with pytest.raises(Conflict) as info:
        await DeleteAdmin(repo).execute(actor_id="u2", user_id="u1")
    assert info.value.code == "admin.last_super_admin"
    assert "u1" in repo.users


async def test_delete_super_admin_allowed_when_backup_exists() -> None:
    repo = FakeAdminRepo()
    repo.seed("u1", "root")
    repo.seed("u2", "root2")

    deleted = await DeleteAdmin(repo).execute(actor_id="u2", user_id="u1")
    assert deleted.username == "root"
    assert "u1" not in repo.users
    assert repo.commits == 1


async def test_disabled_super_admin_does_not_count_as_backup() -> None:
    repo = FakeAdminRepo()
    repo.seed("u1", "root")
    repo.seed("u2", "root2", status=AdminStatus.DISABLED)

    with pytest.raises(Conflict) as info:
        await DeleteAdmin(repo).execute(actor_id="u2", user_id="u1")
    assert info.value.code == "admin.last_super_admin"


async def test_demote_last_super_admin_rejected() -> None:
    repo = FakeAdminRepo()
    repo.seed("u1", "root")
    repo.seed("u2", "ops", role="operator")

    with pytest.raises(Conflict) as info:
        await UpdateAdmin(repo).execute(actor_id="u2", user_id="u1", role="operator")
    assert info.value.code == "admin.last_super_admin"
    assert repo.users["u1"].role == "super_admin"


async def test_disable_last_super_admin_rejected() -> None:
    repo = FakeAdminRepo()
    repo.seed("u1", "root")

    with pytest.raises(Conflict) as info:
        await UpdateAdmin(repo).execute(actor_id="u1", user_id="u1", status="disabled")
    assert info.value.code == "admin.last_super_admin"
    assert repo.users["u1"].status == AdminStatus.ACTIVE


async def test_demote_super_admin_allowed_with_backup() -> None:
    repo = FakeAdminRepo()
    repo.seed("u1", "root")
    repo.seed("u2", "root2")

    updated = await UpdateAdmin(repo).execute(
        actor_id="u2", user_id="u1", role="operator", display_name="旧超管"
    )
    assert updated.role == "operator"
    assert updated.display_name == "旧超管"


async def test_update_rejects_unknown_role_and_empty_changes() -> None:
    repo = FakeAdminRepo()
    repo.seed("u1", "root")
    repo.seed("u2", "root2")

    with pytest.raises(InvalidArgument) as info:
        await UpdateAdmin(repo).execute(actor_id="u2", user_id="u1", role="ghost")
    assert info.value.code == "admin.unknown_role"

    with pytest.raises(InvalidArgument) as info:
        await UpdateAdmin(repo).execute(actor_id="u2", user_id="u1")
    assert info.value.code == "admin.nothing_to_update"


async def test_update_missing_admin_not_found() -> None:
    repo = FakeAdminRepo()
    repo.seed("u1", "root")
    with pytest.raises(NotFound):
        await UpdateAdmin(repo).execute(actor_id="u1", user_id="ghost", display_name="x")


async def test_reset_password_generates_temporary_and_revokes_sessions() -> None:
    repo = FakeAdminRepo()
    old = repo.seed("u1", "ops", role="operator")
    repo.add_session("s1", "u1")
    repo.add_session("s2", "u1", revoked=True)
    repo.add_session("s3", "u2")

    result = await ResetAdminPassword(repo).execute(
        user_id="u1", policy=AdminAuthPolicy(min_password_length=12)
    )

    assert len(result.password) >= 12
    assert repo.sessions["s1"].revoked_at is not None
    assert repo.sessions["s3"].revoked_at is None
    updated = repo.users["u1"]
    assert updated.must_change_password is True
    assert updated.password_hash != old.password_hash
    assert verify_password(result.password, updated.password_hash) is True


async def test_force_logout_revokes_all_active_sessions() -> None:
    repo = FakeAdminRepo()
    repo.seed("u1", "ops", role="operator")
    repo.add_session("s1", "u1")
    repo.add_session("s2", "u1")
    repo.add_session("s3", "u1", revoked=True)

    revoked = await ForceLogoutAdmin(repo).execute(user_id="u1")
    assert revoked == 2
    assert all(session.revoked_at is not None for session in repo.sessions.values())


async def test_force_logout_missing_admin_not_found() -> None:
    repo = FakeAdminRepo()
    with pytest.raises(NotFound):
        await ForceLogoutAdmin(repo).execute(user_id="ghost")
