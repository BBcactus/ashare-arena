"""管理后台认证单测：密码、权限、登录/锁定、会话校验、改密、引导账号。

不连库：`FakeAdminRepo` 完整实现 `AdminRepositoryPort` 的内存版本。
"""
from __future__ import annotations

import asyncio
import threading
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from app.identity.application.admin_auth import (
    ADMIN_BAD_CREDENTIALS_MESSAGE,
    AdminAuthPolicy,
    AuthenticateAdminSession,
    ChangeAdminPassword,
    CreateAdmin,
    LoginAdmin,
    ensure_bootstrap_admin,
    hash_password,
    verify_password,
)
from app.identity.domain.admin import (
    AdminRole,
    AdminSession,
    AdminStatus,
    AdminUser,
    has_permission,
)
from app.shared.kernel.errors import InvalidArgument, RateLimited, Unauthorized
from app.shared.kernel.time import now_utc
from tests.auth_throttle_fakes import InMemoryAuthThrottle

PASSWORD = "correct-horse-battery"
NEW_PASSWORD = "battery-staple-horse"


def _login_admin(repo, *, throttle: InMemoryAuthThrottle | None = None) -> LoginAdmin:
    """同一 repo 复用同一份节流状态（锁要跨多次 execute 才看得出）。"""
    if throttle is None:
        throttle = getattr(repo, "throttle", None)
        if throttle is None:
            throttle = InMemoryAuthThrottle()
            repo.throttle = throttle
    return LoginAdmin(repo, throttle)


class FakeAdminRepo:
    def __init__(self) -> None:
        self.roles: dict[str, AdminRole] = {
            "super_admin": AdminRole("super_admin", "全权", ("*",)),
            "viewer": AdminRole("viewer", "只读", ("event:stream:read",)),
        }
        self.users: dict[str, AdminUser] = {}
        self.sessions: dict[str, AdminSession] = {}
        self._user_seq = 0
        self._session_seq = 0

    async def commit(self) -> None:
        return None

    async def get_role(self, name: str) -> AdminRole | None:
        return self.roles.get(name)

    async def list_roles(self) -> list[AdminRole]:
        return list(self.roles.values())

    async def create_user(
        self,
        *,
        username: str,
        password_hash: str,
        role: str,
        display_name: str | None,
        must_change_password: bool,
    ) -> AdminUser:
        self._user_seq += 1
        user = AdminUser(
            id=f"user-{self._user_seq}",
            username=username,
            display_name=display_name,
            role=role,
            status=AdminStatus.ACTIVE,
            failed_attempts=0,
            locked_until=None,
            must_change_password=must_change_password,
            last_login_at=None,
            password_hash=password_hash,
        )
        self.users[user.id] = user
        return user

    async def get_user(self, user_id: str) -> AdminUser | None:
        return self.users.get(user_id)

    async def get_user_by_username(self, username: str) -> AdminUser | None:
        return next((u for u in self.users.values() if u.username == username), None)

    async def list_users(self) -> list[AdminUser]:
        return list(self.users.values())

    async def count_users(self) -> int:
        return len(self.users)

    async def mark_login_failure(
        self,
        user_id: str,
        *,
        failed_attempts: int,
        locked_until,
    ) -> None:
        self.users[user_id] = replace(
            self.users[user_id],
            failed_attempts=failed_attempts,
            locked_until=locked_until,
        )

    async def mark_login_success(self, user_id: str, at) -> None:
        self.users[user_id] = replace(
            self.users[user_id],
            failed_attempts=0,
            locked_until=None,
            last_login_at=at,
        )

    async def update_password(
        self, user_id: str, *, password_hash: str, must_change_password: bool
    ) -> None:
        self.users[user_id] = replace(
            self.users[user_id],
            password_hash=password_hash,
            must_change_password=must_change_password,
        )

    async def create_session(
        self,
        *,
        admin_user_id: str,
        token_hash: str,
        ip: str | None,
        user_agent: str | None,
        expires_at,
        idle_expires_at,
    ) -> AdminSession:
        self._session_seq += 1
        session = AdminSession(
            id=f"session-{self._session_seq}",
            admin_user_id=admin_user_id,
            ip=ip,
            user_agent=user_agent,
            expires_at=expires_at,
            idle_expires_at=idle_expires_at,
            revoked_at=None,
        )
        self.sessions[session.id] = session
        self.sessions[token_hash] = session  # 用 hash 当查找键，避免另开索引
        return session

    async def get_session(self, session_id: str) -> AdminSession | None:
        return self.sessions.get(session_id)

    async def get_session_by_token_hash(self, token_hash: str) -> AdminSession | None:
        return self.sessions.get(token_hash)

    async def touch_session(self, session_id: str, idle_expires_at) -> None:
        for key, session in list(self.sessions.items()):
            if session.id == session_id:
                self.sessions[key] = replace(session, idle_expires_at=idle_expires_at)

    async def revoke_session(self, session_id: str, at) -> None:
        for key, session in list(self.sessions.items()):
            if session.id == session_id:
                self.sessions[key] = replace(session, revoked_at=at)

    async def revoke_user_sessions(self, user_id: str, at) -> int:
        count = 0
        for key, session in list(self.sessions.items()):
            if session.admin_user_id == user_id and session.revoked_at is None:
                self.sessions[key] = replace(session, revoked_at=at)
                count += 1
        return count

    async def list_user_sessions(self, user_id: str) -> list[AdminSession]:
        seen: dict[str, AdminSession] = {}
        for session in self.sessions.values():
            if session.admin_user_id == user_id:
                seen[session.id] = session
        return list(seen.values())


def test_password_hash_roundtrip() -> None:
    encoded = hash_password(PASSWORD)
    assert encoded.startswith("scrypt$")
    assert PASSWORD not in encoded
    assert verify_password(PASSWORD, encoded) is True
    assert verify_password("wrong-password-xxx", encoded) is False
    assert verify_password(PASSWORD, "broken") is False


def test_has_permission_wildcards() -> None:
    assert has_permission(("*",), "anything:at:all") is True
    assert has_permission(("event:stream:read",), "event:stream:read") is True
    assert has_permission(("contest:*",), "contest:contest:write") is True
    assert has_permission(("contest:*",), "agent:agent:read") is False
    assert has_permission((), "audit:log:read") is False


async def test_login_success_and_session_auth() -> None:
    repo = FakeAdminRepo()
    policy = AdminAuthPolicy()
    user = await CreateAdmin(repo).execute(
        username="Admin", password=PASSWORD, role="super_admin", policy=policy
    )
    result = await _login_admin(repo).execute(
        username="admin",
        password=PASSWORD,
        ip="127.0.0.1",
        user_agent="pytest",
        policy=policy,
    )
    assert result.token
    assert result.user.username == "admin"
    assert repo.users[user.id].last_login_at is not None
    assert repo.users[user.id].failed_attempts == 0

    principal = await AuthenticateAdminSession(repo).execute(result.token, policy=policy)
    assert principal is not None
    assert principal.user.id == user.id
    assert principal.can("contest:contest:write") is True


async def test_login_locks_after_max_attempts() -> None:
    repo = FakeAdminRepo()
    policy = AdminAuthPolicy(max_attempts=2, lock_minutes=15)
    user = await CreateAdmin(repo).execute(username="ops", password=PASSWORD, policy=policy)

    for _ in range(2):
        with pytest.raises(Unauthorized):
            await _login_admin(repo).execute(
                username="ops",
                password="wrong-password-xxx",
                ip=None,
                user_agent=None,
                policy=policy,
            )

    assert repo.users[user.id].locked_until is not None
    with pytest.raises(RateLimited) as locked:
        await _login_admin(repo).execute(
            username="ops",
            password=PASSWORD,
            ip=None,
            user_agent=None,
            policy=policy,
        )
    assert locked.value.code == "auth.rate_limited"
    assert locked.value.response_headers()["Retry-After"] == "900"


async def test_login_lock_expires_and_recovers() -> None:
    repo = FakeAdminRepo()
    policy = AdminAuthPolicy(max_attempts=2, lock_minutes=15)
    user = await CreateAdmin(repo).execute(username="ops", password=PASSWORD, policy=policy)
    uc = _login_admin(repo)
    start = now_utc()
    for _ in range(2):
        with pytest.raises(Unauthorized):
            await uc.execute(
                username="ops",
                password="wrong-password-xxx",
                ip=None,
                user_agent=None,
                policy=policy,
                now=start,
            )
    with pytest.raises(RateLimited):
        await uc.execute(
            username="ops",
            password=PASSWORD,
            ip=None,
            user_agent=None,
            policy=policy,
            now=start,
        )
    later = start + timedelta(minutes=16)
    result = await uc.execute(
        username="ops",
        password=PASSWORD,
        ip=None,
        user_agent=None,
        policy=policy,
        now=later,
    )
    assert result.token
    assert repo.users[user.id].locked_until is None
    assert repo.users[user.id].failed_attempts == 0


async def test_bad_credentials_error_does_not_leak_admin_existence() -> None:
    repo = FakeAdminRepo()
    policy = AdminAuthPolicy()
    await CreateAdmin(repo).execute(username="ops", password=PASSWORD, policy=policy)
    uc = _login_admin(repo)
    with pytest.raises(Unauthorized) as known:
        await uc.execute(
            username="ops", password="wrong-password-xxx", ip=None, user_agent=None, policy=policy
        )
    with pytest.raises(Unauthorized) as unknown:
        await uc.execute(
            username="ghost",
            password="wrong-password-xxx",
            ip=None,
            user_agent=None,
            policy=policy,
        )
    assert known.value.message == unknown.value.message
    # 不再带 admin_user_id / remaining_attempts 这类可区分存在性的 detail
    assert known.value.detail == {}
    assert unknown.value.detail == {}


async def test_admin_login_constant_cost_scrypt_runs_off_event_loop(monkeypatch) -> None:
    from app.identity.application import admin_auth as admin_auth_module

    started = threading.Event()
    loop_tick = threading.Event()
    seen: dict[str, bool] = {}

    def slow_burn(password: str) -> None:
        started.set()
        seen["loop_ran"] = loop_tick.wait(1.0)

    async def ticker() -> None:
        while not started.is_set():
            await asyncio.sleep(0.001)
        await asyncio.sleep(0)
        loop_tick.set()

    monkeypatch.setattr(admin_auth_module, "_burn_password_check", slow_burn)
    tick = asyncio.create_task(ticker())
    login = asyncio.create_task(
        _login_admin(FakeAdminRepo()).execute(
            username="ghost",
            password="wrong-password-xxx",
            ip=None,
            user_agent=None,
            policy=AdminAuthPolicy(),
        )
    )
    with pytest.raises(Unauthorized):
        await login
    await tick
    assert seen["loop_ran"] is True


async def test_unknown_admin_username_is_burned_and_locked_same_as_known(
    monkeypatch,
) -> None:
    from app.identity.application import admin_auth as admin_auth_module

    burns: list[str] = []
    real_burn = admin_auth_module._burn_password_check

    def spy(password: str) -> None:
        burns.append(password)
        real_burn(password)

    monkeypatch.setattr(admin_auth_module, "_burn_password_check", spy)
    repo = FakeAdminRepo()
    policy = AdminAuthPolicy(max_attempts=2, lock_minutes=15)
    uc = _login_admin(repo)
    for _ in range(2):
        with pytest.raises(Unauthorized):
            await uc.execute(
                username="ghost",
                password="wrong-password-xxx",
                ip=None,
                user_agent=None,
                policy=policy,
            )
    # 不存在的用户名也跑了同成本 scrypt（防时序枚举）
    assert burns == ["wrong-password-xxx", "wrong-password-xxx"]
    with pytest.raises(RateLimited):
        await uc.execute(
            username="ghost",
            password=PASSWORD,
            ip=None,
            user_agent=None,
            policy=policy,
        )


async def test_admin_ip_level_rate_limit_covers_unknown_usernames() -> None:
    repo = FakeAdminRepo()
    policy = AdminAuthPolicy(max_attempts=100, ip_max_attempts=2, lock_minutes=15)
    uc = _login_admin(repo)
    for name in ("ghost1", "ghost2"):
        with pytest.raises(Unauthorized):
            await uc.execute(
                username=name,
                password="wrong-password-xxx",
                ip="198.51.100.7",
                user_agent=None,
                policy=policy,
            )
    with pytest.raises(RateLimited) as locked:
        await uc.execute(
            username="ghost3",
            password="wrong-password-xxx",
            ip="198.51.100.7",
            user_agent=None,
            policy=policy,
        )
    assert locked.value.code == "auth.rate_limited"
    assert locked.value.retry_after and locked.value.retry_after > 0


async def test_disabled_admin_cannot_login() -> None:
    """停用 + 正确口令对外与错口令不可区分（BF2）；原因只挂内部审计属性。"""
    repo = FakeAdminRepo()
    policy = AdminAuthPolicy()
    user = await CreateAdmin(repo).execute(username="ops", password=PASSWORD, policy=policy)
    repo.users[user.id] = replace(repo.users[user.id], status=AdminStatus.DISABLED)
    with pytest.raises(Unauthorized) as disabled:
        await _login_admin(repo).execute(
            username="ops", password=PASSWORD, ip=None, user_agent=None, policy=policy
        )
    # 与错口令完全同形态：同异常类（401）、同文案、同错误码
    with pytest.raises(Unauthorized) as wrong:
        await _login_admin(repo).execute(
            username="ops",
            password="wrong-password-9",
            ip=None,
            user_agent=None,
            policy=policy,
        )
    assert type(disabled.value) is type(wrong.value)
    assert disabled.value.http_status == wrong.value.http_status == 401
    assert disabled.value.code == wrong.value.code
    assert disabled.value.message == wrong.value.message == ADMIN_BAD_CREDENTIALS_MESSAGE
    # 审计联动仍完整：UUID 与停用原因只挂内部属性，不进对外 detail
    assert getattr(disabled.value, "audit_actor_id", None) == user.id
    assert getattr(disabled.value, "audit_reason", None) == "disabled"
    assert "disabled" not in str(disabled.value.detail)


async def test_expired_idle_session_is_rejected() -> None:
    repo = FakeAdminRepo()
    policy = AdminAuthPolicy(idle_minutes=30)
    await CreateAdmin(repo).execute(username="ops", password=PASSWORD, policy=policy)
    result = await _login_admin(repo).execute(
        username="ops", password=PASSWORD, ip=None, user_agent=None, policy=policy
    )
    later = now_utc() + timedelta(minutes=31)
    principal = await AuthenticateAdminSession(repo).execute(
        result.token, policy=policy, now=later
    )
    assert principal is None


async def test_change_password_revokes_all_sessions() -> None:
    repo = FakeAdminRepo()
    policy = AdminAuthPolicy()
    user = await CreateAdmin(repo).execute(username="ops", password=PASSWORD, policy=policy)
    first = await _login_admin(repo).execute(
        username="ops", password=PASSWORD, ip=None, user_agent=None, policy=policy
    )
    second = await _login_admin(repo).execute(
        username="ops", password=PASSWORD, ip=None, user_agent=None, policy=policy
    )

    await ChangeAdminPassword(repo).execute(
        user_id=user.id,
        old_password=PASSWORD,
        new_password=NEW_PASSWORD,
        policy=policy,
    )

    assert repo.sessions[first.session.id].revoked_at is not None
    assert repo.sessions[second.session.id].revoked_at is not None
    assert await AuthenticateAdminSession(repo).execute(first.token, policy=policy) is None
    assert verify_password(NEW_PASSWORD, repo.users[user.id].password_hash) is True
    assert repo.users[user.id].must_change_password is False

    with pytest.raises(Unauthorized):
        await _login_admin(repo).execute(
            username="ops",
            password=PASSWORD,
            ip=None,
            user_agent=None,
            policy=policy,
        )
    assert (
        await _login_admin(repo).execute(
            username="ops",
            password=NEW_PASSWORD,
            ip=None,
            user_agent=None,
            policy=policy,
        )
    ).token


async def test_change_password_rejects_short_new_password() -> None:
    repo = FakeAdminRepo()
    policy = AdminAuthPolicy(min_password_length=12)
    user = await CreateAdmin(repo).execute(username="ops", password=PASSWORD, policy=policy)
    with pytest.raises(InvalidArgument):
        await ChangeAdminPassword(repo).execute(
            user_id=user.id,
            old_password=PASSWORD,
            new_password="short",
            policy=policy,
        )


async def test_bootstrap_only_when_no_admin_exists() -> None:
    repo = FakeAdminRepo()
    policy = AdminAuthPolicy()
    created = await ensure_bootstrap_admin(
        repo, username="root", password=PASSWORD, policy=policy
    )
    assert created is not None
    assert created.role == "super_admin"
    assert created.must_change_password is True
    assert (
        await ensure_bootstrap_admin(repo, username="root2", password=PASSWORD, policy=policy)
        is None
    )
    assert await ensure_bootstrap_admin(repo, username="", password="", policy=policy) is None


async def test_admin_session_slide_can_be_deferred_until_body_accepted() -> None:
    """P2-B：`slide=` 回调把续期交给调用方延后执行；不传时保持同事务写。"""
    repo = FakeAdminRepo()
    policy = AdminAuthPolicy(idle_minutes=30)
    await CreateAdmin(repo).execute(username="ops", password=PASSWORD, policy=policy)
    result = await _login_admin(repo).execute(
        username="ops", password=PASSWORD, ip=None, user_agent=None, policy=policy
    )
    original = repo.sessions[result.session.id].idle_expires_at

    deferred: list[tuple[str, datetime]] = []

    async def slide(session_id: str, idle_expires_at: datetime) -> None:
        deferred.append((session_id, idle_expires_at))

    principal = await AuthenticateAdminSession(repo).execute(
        result.token, policy=policy, now=now_utc() + timedelta(minutes=1), slide=slide
    )
    assert principal is not None
    assert deferred and deferred[0][0] == result.session.id
    assert deferred[0][1] > original
    # 预检阶段只登记，仓储尚未被写
    assert repo.sessions[result.session.id].idle_expires_at == original

    # 无回调（无预检缓存的请求）：同事务写，行为与改造前一致。
    later = now_utc() + timedelta(minutes=1)
    principal2 = await AuthenticateAdminSession(repo).execute(
        result.token, policy=policy, now=later
    )
    assert principal2 is not None
    assert repo.sessions[result.session.id].idle_expires_at > original
