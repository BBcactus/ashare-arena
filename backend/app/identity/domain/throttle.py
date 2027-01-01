"""认证防爆破策略与端口（安全扫描 VULN-05）。

用户登录 / 管理员登录按「账号 + 来源 IP」两个维度记失败并临时锁定；
注册 / 配对码兑换按来源 IP 做固定窗口限额。计数与锁都存在数据库
（`auth_throttle` 表），靠行锁串行化「读计数 → 加一 → 判锁」，跨进程 / 多实例
下不会超发；不依赖进程内 TTLCache，也不依赖当前未接线的 Redis。

本模块只放零框架依赖的值对象、key 拼接与端口协议；PostgreSQL 实现见
`app/identity/infrastructure/throttle.py`。
"""
from __future__ import annotations

import hashlib
import hmac
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True, slots=True)
class AttemptPolicy:
    """失败锁定策略：`window_minutes` 内失败 `max_attempts` 次 → 锁 `lock_minutes`。"""

    max_attempts: int
    window_minutes: float
    lock_minutes: float


@dataclass(frozen=True, slots=True)
class RateLimitPolicy:
    """固定窗口限额：`window_minutes` 内最多 `limit` 次。"""

    limit: int
    window_minutes: float


@dataclass(frozen=True, slots=True)
class LoginThrottlePolicy:
    """登录的两维限流：按规范化用户名与按来源 IP 各自独立计数/锁定。"""

    account: AttemptPolicy
    ip: AttemptPolicy


@dataclass(frozen=True, slots=True)
class FailureOutcome:
    """一次失败记录的结果。"""

    failures: int
    locked_until: datetime | None
    #: `False` = 记录时该 key 已在锁定期，本次不计数（调用方按 429 处理）。
    counted: bool


@dataclass(frozen=True, slots=True)
class QuotaOutcome:
    """一次固定窗口配额消费的结果。"""

    allowed: bool
    used: int
    limit: int
    retry_after_seconds: int


class AuthThrottlePort(Protocol):
    async def locked_until(self, key: str, *, now: datetime) -> datetime | None:
        """key 当前锁到什么时候；不在锁定期或没有记录返回 None。"""
        ...

    async def record_failure(
        self, key: str, *, policy: AttemptPolicy, now: datetime
    ) -> FailureOutcome:
        """原子记录一次失败并返回是否触发/处于锁定。"""
        ...

    async def consume(
        self, key: str, *, policy: RateLimitPolicy, now: datetime
    ) -> QuotaOutcome:
        """原子消费一次固定窗口配额。"""
        ...

    async def clear(self, key: str) -> None:
        """清除一个 key 的状态（登录成功清零对应计数）。"""
        ...


# key 统一在这里拼：改了前缀旧计数会失联，所以不允许调用方自己写字符串字面量。
# IP 不直接进 key：先经 `opaque_ip` HMAC（/hash）成定长 token，库里不落明文 IP。
def opaque_ip(ip: str, *, secret: str = "") -> str:
    """把来源 IP 变成不可直读的定长 token（HMAC-SHA256，截 32 hex）。

    `secret` 为空时退化为纯 SHA-256，只应出现在无配置的单测/本地兜底；
    生产由 `AUTH_THROTTLE_IP_HASH_SECRET`（留空则用 `USER_JWT_SECRET`）提供。
    """
    return hmac.new(
        (secret or "").encode("utf-8"), ip.encode("utf-8"), hashlib.sha256
    ).hexdigest()[:32]


def user_login_username_key(username: str) -> str:
    return f"user-login:username:{username}"


def user_login_ip_key(ip_token: str) -> str:
    return f"user-login:ip:{ip_token}"


def user_refresh_ip_key(ip_token: str) -> str:
    """refresh 失败计数的 key（与登录同表同策略、不同命名空间）。

    不共用 `user-login:ip:*`：登录失败不该把刷新一起锁掉（反之亦然），两个动作的
    触发面不同——刷新是浏览器自动发起的，误锁会直接表现为「用户被踢下线」。
    """
    return f"user-refresh:ip:{ip_token}"


def admin_login_username_key(username: str) -> str:
    return f"admin-login:username:{username}"


def admin_login_ip_key(ip_token: str) -> str:
    return f"admin-login:ip:{ip_token}"


def register_ip_key(ip_token: str) -> str:
    return f"register:ip:{ip_token}"


def pairing_exchange_ip_key(ip_token: str) -> str:
    return f"pairing-exchange:ip:{ip_token}"


def seconds_until(moment: datetime | None, now: datetime) -> int:
    """到 `moment` 还有多少秒（向上取整，至少 1）；用于 `Retry-After`。"""
    if moment is None:
        return 0
    return max(1, math.ceil((moment - now).total_seconds()))
