"""认证节流的纯内存实现：只给无库单测用。

语义与 `app/identity/infrastructure/throttle.py` 保持一致（窗口重置、锁定、
配额封顶），用来在不连库的用例里驱动登录/注册的防爆破分支。
真正的并发/原子性由 `tests/test_auth_rate_limit.py` 打真库验证。
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta

from app.identity.domain.throttle import (
    AttemptPolicy,
    FailureOutcome,
    LoginThrottlePolicy,
    QuotaOutcome,
    RateLimitPolicy,
)


class InMemoryAuthThrottle:
    def __init__(self) -> None:
        # key -> (failures, window_started_at, locked_until)
        self.rows: dict[str, tuple[int, datetime, datetime | None]] = {}

    async def locked_until(self, key: str, *, now: datetime) -> datetime | None:
        row = self.rows.get(key)
        if row is None:
            return None
        locked_until = row[2]
        if locked_until is None or locked_until <= now:
            return None
        return locked_until

    async def record_failure(
        self, key: str, *, policy: AttemptPolicy, now: datetime
    ) -> FailureOutcome:
        failures, started, locked_until = self.rows.get(key, (0, now, None))
        if locked_until is not None and locked_until > now:
            return FailureOutcome(failures, locked_until, counted=False)
        window_floor = now - timedelta(minutes=policy.window_minutes)
        if started <= window_floor or (
            locked_until is not None and locked_until <= now
        ):
            failures, started = 1, now
        else:
            failures += 1
        locked_until = (
            now + timedelta(minutes=policy.lock_minutes)
            if failures >= policy.max_attempts
            else None
        )
        self.rows[key] = (failures, started, locked_until)
        return FailureOutcome(failures, locked_until, counted=True)

    async def consume(
        self, key: str, *, policy: RateLimitPolicy, now: datetime
    ) -> QuotaOutcome:
        failures, started, locked_until = self.rows.get(key, (0, now, None))
        window_floor = now - timedelta(minutes=policy.window_minutes)
        if started <= window_floor:
            failures, started = 0, now
        if failures < policy.limit:
            failures += 1
            allowed = True
        else:
            allowed = False
        self.rows[key] = (failures, started, locked_until)
        retry_after = 0
        if not allowed:
            window_end = started + timedelta(minutes=policy.window_minutes)
            retry_after = max(1, math.ceil((window_end - now).total_seconds()))
        return QuotaOutcome(allowed, failures, policy.limit, retry_after)

    async def clear(self, key: str) -> None:
        self.rows.pop(key, None)


def login_policy(
    *,
    account_max: int = 5,
    ip_max: int = 20,
    window_minutes: float = 15.0,
    lock_minutes: float = 15.0,
) -> LoginThrottlePolicy:
    return LoginThrottlePolicy(
        account=AttemptPolicy(account_max, window_minutes, lock_minutes),
        ip=AttemptPolicy(ip_max, window_minutes, lock_minutes),
    )
