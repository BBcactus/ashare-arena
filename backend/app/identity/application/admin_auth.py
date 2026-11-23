"""管理后台认证用例（`docs/admin-console.md` §1.2）。

密码用 scrypt（Python 标准库，内存成本 16MB/次），不引入额外依赖；会话 token 只存 sha256。
登录失败计数与锁定都在这里做，HTTP 层只负责落审计和发 Cookie。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.identity.domain.admin import (
    SUPER_ADMIN_ROLE,
    AdminPrincipal,
    AdminRole,
    AdminSession,
    AdminUser,
)
from app.identity.domain.admin_ports import AdminRepositoryPort
from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument, NotFound, Unauthorized
from app.shared.kernel.time import now_utc, to_beijing_iso

SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024
SALT_BYTES = 16
TOKEN_BYTES = 32


@dataclass(frozen=True, slots=True)
class AdminAuthPolicy:
    session_hours: float = 8.0
    idle_minutes: float = 30.0
    max_attempts: int = 5
    lock_minutes: float = 15.0
    min_password_length: int = 12


@dataclass(frozen=True, slots=True)
class LoginResult:
    token: str
    user: AdminUser
    role: AdminRole
    session: AdminSession


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
        maxmem=SCRYPT_MAXMEM,
    )
    return "$".join(
        (
            "scrypt",
            str(SCRYPT_N),
            str(SCRYPT_R),
            str(SCRYPT_P),
            _b64encode(salt),
            _b64encode(digest),
        )
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n, r, p, salt_b64, digest_b64 = encoded.split("$")
        if scheme != "scrypt":
            return False
        salt = _b64decode(salt_b64)
        expected = _b64decode(digest_b64)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
            maxmem=SCRYPT_MAXMEM,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def validate_password(password: str, *, min_length: int) -> None:
    if len(password) < min_length:
        raise InvalidArgument(f"密码至少 {min_length} 位")
    if password != password.strip():
        raise InvalidArgument("密码首尾不能有空白字符")


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _burn_password_check(password: str) -> None:
    """用户不存在时也做一次同等成本的 hash，避免用户名枚举的时序差。"""
    hashlib.scrypt(
        password.encode("utf-8"),
        salt=b"\x00" * SALT_BYTES,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
        maxmem=SCRYPT_MAXMEM,
    )


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(raw: str) -> bytes:
    return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))


@dataclass(slots=True)
class LoginAdmin:
    repo: AdminRepositoryPort

    async def execute(
        self,
        *,
        username: str,
        password: str,
        ip: str | None,
        user_agent: str | None,
        policy: AdminAuthPolicy,
        now: datetime | None = None,
    ) -> LoginResult:
        now = now or now_utc()
        username = username.strip().lower()
        if not username or not password:
            raise Unauthorized("用户名或密码错误")

        user = await self.repo.get_user_by_username(username)
        if user is None:
            _burn_password_check(password)
            raise Unauthorized("用户名或密码错误")

        if not user.active:
            raise Forbidden("管理员账号已停用", detail={"admin_user_id": user.id})

        if user.locked_until is not None and user.locked_until > now:
            raise Forbidden(
                "管理员账号已锁定，请稍后再试",
                detail={
                    "admin_user_id": user.id,
                    "locked_until": to_beijing_iso(user.locked_until),
                },
            )

        previous_attempts = (
            0
            if user.locked_until is not None and user.locked_until <= now
            else user.failed_attempts
        )

        if not verify_password(password, user.password_hash):
            attempts = previous_attempts + 1
            locked_until = None
            if attempts >= policy.max_attempts:
                locked_until = now + timedelta(minutes=policy.lock_minutes)
            await self.repo.mark_login_failure(
                user.id, failed_attempts=attempts, locked_until=locked_until
            )
            await self.repo.commit()
            detail: dict = {
                "admin_user_id": user.id,
                "username": user.username,
                "remaining_attempts": max(0, policy.max_attempts - attempts),
            }
            if locked_until is not None:
                detail["locked_until"] = to_beijing_iso(locked_until)
            raise Unauthorized("用户名或密码错误", detail=detail)

        role = await self.repo.get_role(user.role)
        if role is None:
            raise Forbidden("管理员角色不存在", detail={"role": user.role})

        token = secrets.token_urlsafe(TOKEN_BYTES)
        absolute_expiry = now + timedelta(hours=policy.session_hours)
        idle_expiry = min(now + timedelta(minutes=policy.idle_minutes), absolute_expiry)
        session = await self.repo.create_session(
            admin_user_id=user.id,
            token_hash=hash_session_token(token),
            ip=ip,
            user_agent=(user_agent or "")[:512] or None,
            expires_at=absolute_expiry,
            idle_expires_at=idle_expiry,
        )
        await self.repo.mark_login_success(user.id, now)
        await self.repo.commit()
        return LoginResult(token=token, user=user, role=role, session=session)


@dataclass(slots=True)
class AuthenticateAdminSession:
    """Cookie token → 管理员身份；空闲会话滑动续期（每次最多写一次/30s）。"""

    repo: AdminRepositoryPort

    async def execute(
        self,
        token: str,
        *,
        policy: AdminAuthPolicy,
        now: datetime | None = None,
    ) -> AdminPrincipal | None:
        if not token:
            return None
        now = now or now_utc()
        session = await self.repo.get_session_by_token_hash(hash_session_token(token))
        if session is None or session.revoked_at is not None:
            return None
        if session.expires_at <= now or session.idle_expires_at <= now:
            return None

        user = await self.repo.get_user(session.admin_user_id)
        if user is None or not user.active:
            return None
        role = await self.repo.get_role(user.role)
        if role is None:
            return None

        refreshed = min(now + timedelta(minutes=policy.idle_minutes), session.expires_at)
        if refreshed - session.idle_expires_at > timedelta(seconds=30):
            await self.repo.touch_session(session.id, refreshed)
            await self.repo.commit()

        return AdminPrincipal(
            user=user,
            role=role,
            session_id=session.id,
            permissions=role.permissions,
        )


@dataclass(slots=True)
class CreateAdmin:
    repo: AdminRepositoryPort

    async def execute(
        self,
        *,
        username: str,
        password: str,
        role: str = SUPER_ADMIN_ROLE,
        display_name: str | None = None,
        must_change_password: bool = True,
        policy: AdminAuthPolicy | None = None,
    ) -> AdminUser:
        policy = policy or AdminAuthPolicy()
        username = username.strip().lower()
        if not username:
            raise InvalidArgument("管理员用户名必填")
        if len(username) > 64:
            raise InvalidArgument("管理员用户名最长 64 位")
        validate_password(password, min_length=policy.min_password_length)
        if await self.repo.get_role(role) is None:
            raise InvalidArgument("管理员角色不存在", detail={"role": role})
        if await self.repo.get_user_by_username(username) is not None:
            raise Conflict("管理员用户名已存在", detail={"username": username})

        user = await self.repo.create_user(
            username=username,
            password_hash=hash_password(password),
            role=role,
            display_name=(display_name or "").strip() or None,
            must_change_password=must_change_password,
        )
        await self.repo.commit()
        return user


@dataclass(slots=True)
class ChangeAdminPassword:
    repo: AdminRepositoryPort

    async def execute(
        self,
        *,
        user_id: str,
        old_password: str,
        new_password: str,
        policy: AdminAuthPolicy,
        now: datetime | None = None,
    ) -> None:
        now = now or now_utc()
        user = await self.repo.get_user(user_id)
        if user is None:
            raise NotFound("管理员不存在", detail={"admin_user_id": user_id})
        if not verify_password(old_password, user.password_hash):
            raise Unauthorized("原密码不正确")
        validate_password(new_password, min_length=policy.min_password_length)
        if verify_password(new_password, user.password_hash):
            raise InvalidArgument("新密码不能与原密码相同")
        await self.repo.update_password(
            user.id, password_hash=hash_password(new_password), must_change_password=False
        )
        await self.repo.revoke_user_sessions(user.id, now)
        await self.repo.commit()


@dataclass(slots=True)
class LogoutAdmin:
    repo: AdminRepositoryPort

    async def execute(self, *, session_id: str, now: datetime | None = None) -> None:
        await self.repo.revoke_session(session_id, now or now_utc())
        await self.repo.commit()


@dataclass(slots=True)
class ListAdminSessions:
    repo: AdminRepositoryPort

    async def execute(self, user_id: str) -> list[AdminSession]:
        return await self.repo.list_user_sessions(user_id)


@dataclass(slots=True)
class RevokeAdminSession:
    repo: AdminRepositoryPort

    async def execute(
        self, *, user_id: str, session_id: str, now: datetime | None = None
    ) -> None:
        session = await self.repo.get_session(session_id)
        if session is None or session.admin_user_id != user_id:
            raise NotFound("会话不存在", detail={"session_id": session_id})
        await self.repo.revoke_session(session_id, now or now_utc())
        await self.repo.commit()


async def ensure_bootstrap_admin(
    repo: AdminRepositoryPort,
    *,
    username: str,
    password: str,
    policy: AdminAuthPolicy,
) -> AdminUser | None:
    """首次启动建超管：仅当库里一个管理员都没有且配置了账号密码。"""
    if not username or not password:
        return None
    if await repo.count_users() > 0:
        return None
    return await CreateAdmin(repo).execute(
        username=username,
        password=password,
        role=SUPER_ADMIN_ROLE,
        display_name="初始管理员",
        must_change_password=True,
        policy=policy,
    )


__all__ = [
    "AdminAuthPolicy",
    "AuthenticateAdminSession",
    "ChangeAdminPassword",
    "CreateAdmin",
    "ListAdminSessions",
    "LoginAdmin",
    "LoginResult",
    "LogoutAdmin",
    "RevokeAdminSession",
    "ensure_bootstrap_admin",
    "hash_password",
    "hash_session_token",
    "validate_password",
    "verify_password",
]
