"""用户会话用例：登录签发、刷新轮换（重用检测）、登出撤销、过期回收（item 224）。

编排原则（`docs/security.md` §一「会话撤销与刷新族」）：

- **提交时机交给调用方**：本模块的写只 flush。登录与节流清零、撤销与审计、
  改口令与整族撤销必须落进同一个事务——不允许「token 已撤但审计丢」；唯一例外是
  `PurgeExpiredUserSessions`（纯回收作业，每批一提交，锁不跨批持有）。
- refresh 明文只在签发响应（Set-Cookie）出现一次；库里只有 HMAC 摘要
  （`domain/session.refresh_token_digest`，密钥复用 `USER_JWT_SECRET`、输入域分隔——
  换密钥 = access 与 refresh 一起作废，等价于一次全员重登的运维动作）。
- 重用检测：出示已撤销的 refresh（含已换发的旧票）→ 整族撤销并抛
  `RefreshReuseDetected`，由路由补审计后一起提交。

`LoginUser`（`users.py`）负责口令校验与节流；合法用户拿到后、同一次事务里由
`issue_session` 登记会话并签发双令牌。
"""
from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from app.identity.domain.ports import IdentityRepositoryPort
from app.identity.domain.session import (
    SessionRevokeReason,
    UserSession,
    UserSessionPort,
    refresh_token_digest,
)
from app.shared.kernel.jwt import ACCESS_TOKEN_TYPE, TokenError, encode_token
from app.shared.kernel.time import now_utc

#: refresh token 熵源：256-bit 不透明随机值（`secrets.token_urlsafe(32)` ≈ 43 字符）。
REFRESH_TOKEN_BYTES = 32

#: refresh 校验失败（未知 / 已过期 / 用户停用）对外统一这句话 + `auth.token_invalid`：
#: 不给探测者区分「票不存在」与「票过期」的信号。
REFRESH_FAILED_MESSAGE = "刷新凭证无效或已过期，请重新登录"


def new_refresh_token() -> str:
    return secrets.token_urlsafe(REFRESH_TOKEN_BYTES)


class RefreshReuseDetected(Exception):
    """已撤销的 refresh 被再次出示（盗用信号）。

    抛出时整族撤销已在当前事务内 flush（未提交）：调用方必须**先写审计再一起
    commit**，然后按 401 处理；审计写失败让撤销一起回滚（宁可没撤成，不能撤了没账）。
    """

    def __init__(self, *, user_id: UUID, family_id: UUID, revoked_rows: int) -> None:
        self.user_id = user_id
        self.family_id = family_id
        self.revoked_rows = revoked_rows
        super().__init__(f"refresh reuse detected (family={family_id})")


@dataclass(frozen=True, slots=True)
class IssuedSession:
    """一次签发（登录或轮换）的产物：access 明文 + 一次性 refresh 明文 + 锚点。"""

    access_token: str
    access_expires_at: datetime
    refresh_token: str
    session_id: UUID      # = access JWT 的 `jti` = `user_session.id`
    family_id: UUID
    session_expires_at: datetime


async def issue_session(
    sessions: UserSessionPort,
    *,
    jwt_secret: str,
    access_ttl_minutes: float,
    refresh_ttl_days: float,
    user_id: UUID,
    principal_id: UUID,
    username: str,
    token_version: int,
    family_id: UUID,
    device_label: str,
    ip_token: str | None,
    now: datetime,
) -> IssuedSession:
    """签一张短效 access（`typ=access` + `jti`）+ 一个新 refresh，并登记 `user_session` 行。

    `session_id` 同时写进 JWT 的 `jti` 与行主键：撤销判定就是查这一行
    （存在、未撤销、未过期，三者缺一即 401）。
    """
    session_id = uuid4()
    refresh_plain = new_refresh_token()
    digest = refresh_token_digest(refresh_plain, secret=jwt_secret)
    session_expires_at = now + timedelta(days=refresh_ttl_days)
    await sessions.create(
        session_id=session_id,
        user_id=user_id,
        family_id=family_id,
        refresh_hash=digest,
        expires_at=session_expires_at,
        device_label=device_label,
        ip_token=ip_token,
        now=now,
    )
    access_token, access_expires_at = encode_token(
        subject=principal_id,
        claims={"uid": str(user_id), "name": username, "ver": token_version},
        secret=jwt_secret,
        ttl_hours=0,
        ttl_minutes=access_ttl_minutes,
        jti=str(session_id),
        token_type=ACCESS_TOKEN_TYPE,
    )
    return IssuedSession(
        access_token=access_token,
        access_expires_at=access_expires_at,
        refresh_token=refresh_plain,
        session_id=session_id,
        family_id=family_id,
        session_expires_at=session_expires_at,
    )


async def access_row_usable(
    sessions: UserSessionPort, *, jti: UUID, now: datetime
) -> UserSession | None:
    """鉴权入口共用的撤销判定：行存在、未撤销、未过期才返回行；否则 None。"""
    row = await sessions.get_by_jti(jti)
    if row is None or not row.active_at(now):
        return None
    return row


@dataclass(slots=True)
class RefreshUserSession:
    """`POST /auth/refresh`：轮换（旧票立即作废、同族继承）+ 重用检测。"""

    sessions: UserSessionPort
    repo: IdentityRepositoryPort
    jwt_secret: str
    access_ttl_minutes: float
    refresh_ttl_days: float

    async def execute(
        self, *, refresh_token: str, now: datetime | None = None
    ) -> IssuedSession:
        now = now or now_utc()
        digest = refresh_token_digest(refresh_token, secret=self.jwt_secret)
        row = await self.sessions.get_by_refresh_hash(digest)
        if row is None:
            # 未知票（从未签发 / 已被保留期清扫）：只拒这一次，不动任何族。
            raise TokenError(REFRESH_FAILED_MESSAGE)
        if row.revoked:
            # 重用检测：已换发 / 已登出的票被再次出示 → 整族撤销（含此刻还活着的票），
            # 抛错交路由写审计。并发双刷新一轮后到的一轮也会走到这里（行已被前者作废）：
            # 宁可让竞态受害者重新登录，不给重放者留活口。
            revoked = await self.sessions.revoke_family(
                row.family_id, reason=SessionRevokeReason.REUSE_DETECTED, now=now
            )
            await self.sessions.mark_used(row.id, now=now)
            raise RefreshReuseDetected(
                user_id=row.user_id, family_id=row.family_id, revoked_rows=revoked
            )
        if row.expires_at <= now:
            raise TokenError(REFRESH_FAILED_MESSAGE)
        user = await self.repo.get_user_by_id(row.user_id)
        if user is None or not user.active:
            # 停用 / 删号：正常路径整族撤销已把行置终态，这里防「漏网行」换新票。
            raise TokenError(REFRESH_FAILED_MESSAGE)
        await self.sessions.mark_used(row.id, now=now)
        await self.sessions.revoke_by_id(
            row.id, reason=SessionRevokeReason.ROTATED, now=now
        )
        return await issue_session(
            self.sessions,
            jwt_secret=self.jwt_secret,
            access_ttl_minutes=self.access_ttl_minutes,
            refresh_ttl_days=self.refresh_ttl_days,
            user_id=user.id,
            principal_id=user.principal_id,
            username=user.username,
            token_version=user.token_version,
            family_id=row.family_id,
            device_label=row.device_label,
            ip_token=row.ip_token,
            now=now,
        )


@dataclass(slots=True)
class LogoutUserSession:
    """`POST /auth/logout`：撤销当前会话（= 当前刷新族）或该用户全部会话。"""

    sessions: UserSessionPort

    async def execute(
        self,
        *,
        user_id: UUID,
        session_id: UUID | None,
        all_sessions: bool,
        now: datetime | None = None,
    ) -> tuple[str, int]:
        """返回 `(reason, revoked_rows)`；reason 进审计 detail，不进日志明文。"""
        now = now or now_utc()
        if all_sessions:
            rows = await self.sessions.revoke_all_for_user(
                user_id, reason=SessionRevokeReason.LOGOUT_ALL, now=now
            )
            return SessionRevokeReason.LOGOUT_ALL.value, rows
        if session_id is None:
            # 升级前签发的旧 token 没有 `jti`：撤销表里没有可撤的行。
            # 兼容口径（docs/security.md §一）：登出只清客户端；要服务端立即踢掉
            # 旧 token 走「改口令 / 管理员重置」推 `token_version` 这条既有原子路径。
            return "legacy_no_jti", 0
        row = await self.sessions.get_by_jti(session_id)
        if row is None or row.user_id != user_id:
            # 票对不上号（伪造 jti / 别人的行）：不动任何族，按已登出幂等返回。
            return SessionRevokeReason.LOGOUT.value, 0
        # 「当前会话」= 当前刷新族：把该族还活着的票一并撤掉，
        # 防止只撤单张 access 后 Cookie 里的 refresh 又换出新票复活会话。
        rows = await self.sessions.revoke_family(
            row.family_id, reason=SessionRevokeReason.LOGOUT, now=now
        )
        return SessionRevokeReason.LOGOUT.value, rows

    async def execute_from_cookie(
        self,
        *,
        refresh_plain: str,
        all_sessions: bool,
        jwt_secret: str,
        now: datetime | None = None,
    ) -> tuple[str, int, UUID] | None:
        """refresh Cookie 支路：access 已过期/已撤销时的幂等登出。

        Cookie 即族属证明（HttpOnly + 服务端只存摘要），按摘要找到行后整族撤销；
        行已撤销（重复登出）也返回 0 行成功。找不到行返回 None（路由按 401 处理）。
        """
        now = now or now_utc()
        row = await self.sessions.get_by_refresh_hash(
            refresh_token_digest(refresh_plain, secret=jwt_secret)
        )
        if row is None:
            return None
        if all_sessions:
            rows = await self.sessions.revoke_all_for_user(
                row.user_id, reason=SessionRevokeReason.LOGOUT_ALL, now=now
            )
            return SessionRevokeReason.LOGOUT_ALL.value, rows, row.user_id
        rows = await self.sessions.revoke_family(
            row.family_id, reason=SessionRevokeReason.LOGOUT, now=now
        )
        return SessionRevokeReason.LOGOUT.value, rows, row.user_id


@dataclass(slots=True)
class PurgeExpiredUserSessions:
    """回收过期 `user_session` 行（`docs/deployment.md` 维护作业表）。

    **保留期口径**：`expires_at` 过后仍保留 `retention_days` 天（默认 7），期内可查
    「这个 jti 曾经是什么、因何撤销」；过线即分批物理删除——撤销原因已同步写进
    `audit_log`（append-only），表本身不承担取证历史。行只删不改，未过保留期的
    行（含仍有效的 refresh 族）绝不误删：判据是 `expires_at < now - retention`。

    每批单独提交（复用 #354 `auth_throttle` 清扫的有界批次模式）：一次作业最多
    `max_batches` 批、每批 `batch_size` 行，删不完留给下一次触发。
    """

    sessions: UserSessionPort
    retention_days: float
    batch_size: int
    max_batches: int

    async def execute(self, *, now: datetime | None = None) -> int:
        now = now or now_utc()
        cutoff = now - timedelta(days=self.retention_days)
        total = 0
        for _ in range(self.max_batches):
            deleted = await self.sessions.purge_expired(
                cutoff=cutoff, batch_size=self.batch_size
            )
            await self.sessions.commit()
            total += deleted
            if deleted == 0:
                break
            # 批间让出事件循环：清扫作业不挤占请求处理。
            await asyncio.sleep(0)
        return total
