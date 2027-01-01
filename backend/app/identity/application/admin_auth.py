"""管理后台认证用例（`docs/admin-console.md` §1.2）。

密码用 scrypt（Python 标准库，内存成本 16MB/次），不引入额外依赖；会话 token 只存 sha256。
登录失败计数与锁定都在这里做，HTTP 层只负责落审计和发 Cookie。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import NoReturn

from app.identity.application.auth_guard import rate_limited_error
from app.identity.domain.admin import (
    SUPER_ADMIN_ROLE,
    AdminPrincipal,
    AdminRole,
    AdminSession,
    AdminUser,
)
from app.identity.domain.admin_ports import AdminRepositoryPort
from app.identity.domain.throttle import (
    AttemptPolicy,
    AuthThrottlePort,
    admin_login_ip_key,
    admin_login_username_key,
    opaque_ip,
    seconds_until,
)
from app.shared.kernel.errors import (
    Conflict,
    DomainError,
    Forbidden,
    InvalidArgument,
    NotFound,
    Unauthorized,
)
from app.shared.kernel.time import now_utc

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
    #: 失败计数窗口（VULN-05）：窗口外的旧失败不再累计
    attempt_window_minutes: float = 15.0
    #: 单来源 IP 窗口内失败上限；与账号维度的 max_attempts 独立
    ip_max_attempts: int = 20
    #: IP 节流 key 的 HMAC 密钥（留空 = 纯 hash，仅测试/本地兜底）
    ip_hash_secret: str = ""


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


ADMIN_BAD_CREDENTIALS_MESSAGE = "用户名或密码错误"
ADMIN_RATE_LIMITED_MESSAGE = "登录尝试过于频繁，请稍后再试"


def _audit_linked(
    exc: DomainError, admin_user_id: str | None, *, reason: str | None = None
) -> DomainError:
    """把已知管理员的 UUID（和内部拒绝原因）挂到异常上，只供 HTTP 层写审计，不进对外 detail。"""
    if admin_user_id:
        exc.audit_actor_id = str(admin_user_id)  # type: ignore[attr-defined]
    if reason:
        exc.audit_reason = reason  # type: ignore[attr-defined]
    return exc


@dataclass(slots=True)
class LoginAdmin:
    """管理员登录：账号维度 + 来源 IP 维度失败锁定（VULN-05）。

    对外语义与用户登录对齐：
    - 失败一律 401 `用户名或密码错误`，**不带 admin_user_id / 剩余次数等**可区分
      账号是否存在的 detail；「账号存在 + 口令正确 + 已停用」也返回同一 401 同文案
      （BF2：登录面不区分停用，`reason=disabled` 只写进审计 detail）；
    - 锁定中 → 429 `auth.rate_limited` + `Retry-After`，口令正确也拒；
    - 不存在的用户名同样跑一次 scrypt（时序收敛）并记账号/IP 失败计数，行为与
      存在账号一致；
    - 账号维度权威计数在 `auth_throttle`，同时镜像到 `admin_user.failed_attempts/
      locked_until`，后台账号列表的「锁定至」仍可见。旧版遗留的
      `admin_user.locked_until` 若仍在未来，照旧按 429 拒。

    `throttle` 必须与 `repo` 共用同一事务 session：失败计数先 `commit()` 再抛错。
    """

    repo: AdminRepositoryPort
    throttle: AuthThrottlePort

    async def execute(
        self,
        *,
        username: str,
        password: str,
        ip: str | None,
        user_agent: str | None,
        policy: AdminAuthPolicy,
        throttle_ip: str | None = None,
        now: datetime | None = None,
    ) -> LoginResult:
        """`ip` 落 admin_session / 审计；`throttle_ip` 只用于 IP 维度限流。

        两者的取值口径已统一为「右→左跳过可信代理后的第一个非可信地址」
        （`shared.audit.context.client_ip`），保留两个参数只为调用点显式区分用途；
        `throttle_ip` 省略时退回 `ip`，无库单测与旧调用行为不变。
        """
        now = now or now_utc()
        username = username.strip().lower()
        if not username or not password:
            raise Unauthorized(ADMIN_BAD_CREDENTIALS_MESSAGE)

        account_key = admin_login_username_key(username)
        throttle_source = throttle_ip if throttle_ip is not None else ip
        ip_key = (
            admin_login_ip_key(
                opaque_ip(throttle_source, secret=policy.ip_hash_secret)
            )
            if throttle_source
            else None
        )
        account_policy = AttemptPolicy(
            max_attempts=policy.max_attempts,
            window_minutes=policy.attempt_window_minutes,
            lock_minutes=policy.lock_minutes,
        )
        ip_policy = AttemptPolicy(
            max_attempts=policy.ip_max_attempts,
            window_minutes=policy.attempt_window_minutes,
            lock_minutes=policy.lock_minutes,
        )
        await self._ensure_unlocked(account_key, now=now)
        if ip_key is not None:
            await self._ensure_unlocked(ip_key, now=now)

        user = await self.repo.get_user_by_username(username)
        if user is not None and user.locked_until is not None and user.locked_until > now:
            # 旧版本把锁记在 admin_user 行上：保留兼容，与 throttle 锁定同口径
            raise _audit_linked(
                rate_limited_error(
                    ADMIN_RATE_LIMITED_MESSAGE, seconds_until(user.locked_until, now)
                ),
                user.id,
            )

        if user is None:
            # scrypt 内存成本 16MB/次：放线程池，避免匿名随机用户名把事件循环卡住
            await asyncio.to_thread(_burn_password_check, password)
            password_ok = False
        else:
            password_ok = await asyncio.to_thread(
                verify_password, password, user.password_hash
            )
        if user is None or not password_ok:
            await self._record_failure(
                user=user,
                account_key=account_key,
                ip_key=ip_key,
                account_policy=account_policy,
                ip_policy=ip_policy,
                now=now,
            )

        if not user.active:
            # 停用账号口令正确才走到这里；对外与错口令不可区分（同 401 同文案，
            # BF2 与用户登录侧同口径）。不回显 admin_user_id，停用原因只以
            # `audit_reason` 随异常挂进 `admin.login.failed` 审计的 detail。
            raise _audit_linked(
                Unauthorized(ADMIN_BAD_CREDENTIALS_MESSAGE), user.id, reason="disabled"
            )

        # 并发下本次校验期间可能被别的失败请求锁上：签发前再确认一次
        await self._ensure_unlocked(account_key, now=now)
        if ip_key is not None:
            await self._ensure_unlocked(ip_key, now=now)

        role = await self.repo.get_role(user.role)
        if role is None:
            raise _audit_linked(Forbidden("管理员角色不存在", detail={"role": user.role}), user.id)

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
        await self.throttle.clear(account_key)
        await self.repo.commit()
        return LoginResult(token=token, user=user, role=role, session=session)

    async def _ensure_unlocked(self, key: str, *, now: datetime) -> None:
        locked_until = await self.throttle.locked_until(key, now=now)
        if locked_until is not None:
            raise rate_limited_error(
                ADMIN_RATE_LIMITED_MESSAGE, seconds_until(locked_until, now)
            )

    async def _record_failure(
        self,
        *,
        user: AdminUser | None,
        account_key: str,
        ip_key: str | None,
        account_policy: AttemptPolicy,
        ip_policy: AttemptPolicy,
        now: datetime,
    ) -> NoReturn:
        account_outcome = await self.throttle.record_failure(
            account_key, policy=account_policy, now=now
        )
        if not account_outcome.counted and account_outcome.locked_until is not None:
            await self.repo.commit()
            raise _audit_linked(
                rate_limited_error(
                    ADMIN_RATE_LIMITED_MESSAGE,
                    seconds_until(account_outcome.locked_until, now),
                ),
                user.id if user is not None else None,
            )
        ip_outcome = None
        if ip_key is not None:
            ip_outcome = await self.throttle.record_failure(
                ip_key, policy=ip_policy, now=now
            )
        if user is not None:
            # 镜像给后台账号列表；权威判定仍是 auth_throttle。
            # 必须排在**两次** `record_failure` 之后（第 5 轮评审 P3-3）：`record_failure`
            # 开头的机会式清扫一到点就 `session.commit()`——与 refresh 侧 `defer_cleanup`
            # 同一形态。业务写若夹在两次计数中间，会被第二笔清扫的提交提前卷走：随后
            # 写入再失败（500 回滚）时镜像已落库、ip 计数丢失，正是本方法结尾显式
            # `commit()` 想避免的分裂态。挪到这里后，清扫的提交点只可能带走节流行本身
            # （计数落库本就是设计），业务写仍由这唯一的显式提交决定命运。
            await self.repo.mark_login_failure(
                user.id,
                failed_attempts=account_outcome.failures,
                locked_until=account_outcome.locked_until,
            )
        await self.repo.commit()
        if (
            ip_outcome is not None
            and not ip_outcome.counted
            and ip_outcome.locked_until is not None
        ):
            raise _audit_linked(
                rate_limited_error(
                    ADMIN_RATE_LIMITED_MESSAGE,
                    seconds_until(ip_outcome.locked_until, now),
                ),
                user.id if user is not None else None,
            )
        raise _audit_linked(
            Unauthorized(ADMIN_BAD_CREDENTIALS_MESSAGE),
            user.id if user is not None else None,
        )


@dataclass(slots=True)
class AuthenticateAdminSession:
    """Cookie token → 管理员身份；空闲会话滑动续期（每次最多写一次/30s）。

    `slide` 可选：预检缓存管理的请求把「写续期」延后到 body 校验通过（item 158
    P2-B），由调用方传入一个零 DB 会话依赖的回调；不传时按原行为在本事务内写。
    """

    repo: AdminRepositoryPort

    async def execute(
        self,
        token: str,
        *,
        policy: AdminAuthPolicy,
        now: datetime | None = None,
        slide: Callable[[str, datetime], Awaitable[None]] | None = None,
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
            if slide is None:
                await self.repo.touch_session(session.id, refreshed)
                await self.repo.commit()
            else:
                await slide(session.id, refreshed)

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
