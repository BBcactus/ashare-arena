"""用户会话撤销（item 224，`docs/security.md` §一「会话撤销与刷新族」）。

一次登录 = 一个**刷新族**（family）：族内每 15 分钟发一张短效 access JWT
（带 `jti`），30 天效期内可用 refresh token 换新的。`user_session` 表一行 =
一张 access 的撤销锚点（`id` 即 `jti`），`refresh_hash` 只存 HMAC、不落明文。

领域规则只有两条，都放在这里（纯 Python，零框架依赖）：

- **重用检测**：**仅**「已换发（`rotated`）的 refresh 再次提交」算盗用信号 → 整族撤销并
  写审计；因正常操作被撤的行（登出 / 退出所有设备 / 改口令 / 停用）再出示只是凭证过期，
  按普通 401 拒。判定与分流在 `application/user_sessions._is_rotated_reuse`；
  换发本身记 `ROTATED`，重用记 `REUSE_DETECTED`。
- **撤销原因的口径**：原因入撤销行与审计 detail，不进日志明文。

PostgreSQL 实现见 `app/identity/infrastructure/session_repository.py`。
"""
from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID

#: refresh 摘要的域分隔前缀：把 `USER_JWT_SECRET` 复用为 HMAC 密钥时与 JWT 签名
#: 的输入域分开；换密钥 = 全族 refresh 作废（与「轮换 `USER_JWT_SECRET` 强制全员
#: 重登」是同一运维动作，见 `docs/deployment.md`）。
REFRESH_DIGEST_DOMAIN = b"arena.user_session.refresh.v1|"


def refresh_token_digest(refresh_token: str, *, secret: str) -> str:
    """refresh 明文 → 入库摘要（HMAC-SHA256 hex）。明文永不落库、永不进日志。"""
    return hmac.new(
        secret.encode("utf-8"), REFRESH_DIGEST_DOMAIN + refresh_token.encode("utf-8"), hashlib.sha256
    ).hexdigest()


class SessionRevokeReason(StrEnum):
    """`user_session.revoke_reason` 的全部取值（新增取值必须同步文档与审计口径）。"""

    #: 用户主动登出（当前会话）
    LOGOUT = "logout"
    #: 用户「退出所有设备」（全部族）
    LOGOUT_ALL = "logout_all"
    #: 刷新轮换：旧 access/refresh 被新签发取代，正常路径
    ROTATED = "rotated"
    #: 已作废的 refresh 被再次提交：整族撤销，按盗用处理（写审计）
    REUSE_DETECTED = "reuse_detected"
    #: 改口令 / 管理员重置：与 `token_version` 同事务撤销该用户全部会话
    PASSWORD_RESET = "password_reset"
    #: 管理员停用账号：与 active 闸同事务撤销该用户全部会话
    ADMIN_DISABLED = "admin_disabled"


#: 领域实体 `UserSession.active_at` 是唯一的「还能用吗」判据；`revoked` 为真只说明
#: 这张票不能再用，**是否算盗用信号要看 `revoke_reason`**（分流见上面「重用检测」）。


@dataclass(frozen=True, slots=True)
class UserSession:
    """`user_session` 一行的值对象：access 撤销锚点 + 族内刷新状态。"""

    id: UUID                    # 即 access JWT 的 `jti`
    user_id: UUID
    family_id: UUID             # 刷新族：一次登录派生的所有轮换共享
    created_at: datetime
    expires_at: datetime        # 刷新截止（= refresh TTL；access 自身的 exp 更短）
    revoked_at: datetime | None = None
    revoke_reason: str | None = None
    last_used_at: datetime | None = None
    device_label: str = ""
    ip_token: str | None = None  # HMAC 化来源 IP（与 auth_throttle 同口径，不落明文）

    @property
    def revoked(self) -> bool:
        return self.revoked_at is not None

    def active_at(self, now: datetime) -> bool:
        """此刻这张票是否可用：未撤销且未过期。"""
        return not self.revoked and self.expires_at > now


class UserSessionPort(Protocol):
    """会话仓储端口：实现必须在调用方事务里操作，不自己 commit。

    `commit` 一律由用例/路由决定——撤销、审计、水位推进要落进同一个事务，
    不允许「token 已撤但审计丢」。
    """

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
        """登记一条会话（`session_id` 即新签 access JWT 的 `jti`）。"""
        ...

    async def get_by_jti(self, session_id: UUID) -> UserSession | None:
        """按 `jti` 取行（撤销判定用）；行不存在返回 None。"""
        ...

    async def get_by_refresh_hash(self, refresh_hash: str) -> UserSession | None:
        """按 refresh 哈希取行。族内轮换后旧行的哈希仍保留（已撤销态），
        所以重用检测能查到「出示的是旧票」。"""
        ...

    async def mark_used(self, session_id: UUID, *, now: datetime) -> None:
        """记旧票最后一次被出示的时间（轮换/重用路径，仅取证用）。"""
        ...

    async def revoke_by_id(
        self, session_id: UUID, *, reason: SessionRevokeReason, now: datetime
    ) -> bool:
        """撤销单张 access（仅当尚未撤销）；返回是否发生了撤销。"""
        ...

    async def revoke_family(
        self, family_id: UUID, *, reason: SessionRevokeReason, now: datetime
    ) -> int:
        """撤销整族（登出 all / 重用检测 / 改口令）；返回撤销行数。"""
        ...

    async def count_active_in_family(self, family_id: UUID, *, now: datetime) -> int:
        """族内仍可换新票的行数（未撤销且 refresh 未过期）。

        给「撤族返回 0 行」的判定做二次确认：READ COMMITTED 下一条 `UPDATE` 只看
        自己的语句快照，并发事务随后插入并提交的后代不在这次的可见范围里。
        """
        ...

    async def revoke_all_for_user(
        self, user_id: UUID, *, reason: SessionRevokeReason, now: datetime
    ) -> int:
        """撤销该用户全部会话行（不论族/是否过期）；返回撤销行数。"""
        ...

    async def purge_expired(
        self, *, cutoff: datetime, batch_size: int
    ) -> int:
        """删除 `expires_at < cutoff` 的行（单批，带上限）；返回删除行数。"""
        ...

    async def commit(self) -> None:
        """提交当前事务（仅回收作业按批提交时用；业务路径由调用方自己掌握提交）。"""
        ...


__all__ = [
    "SessionRevokeReason",
    "UserSession",
    "UserSessionPort",
    "refresh_token_digest",
]
