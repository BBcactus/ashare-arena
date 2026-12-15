"""`AuthThrottlePort` 的 PostgreSQL 实现（VULN-05）。

并发正确性：每个 key 一行，先 `INSERT ... ON CONFLICT DO NOTHING` 保证行存在，
再 `SELECT ... FOR UPDATE` 锁行，在 Python 里按规则推进计数后 `flush`。
行锁持有到事务提交，所以同一 key 的「读计数 → 加一 → 判锁」跨请求/跨进程串行，
不会出现两个并发请求都读到 4 然后各自写 1 的情况。

调用方必须提交事务才算数（见各用例在抛错前的 `commit()`）——异常会把当前事务回滚。
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.domain.throttle import (
    AttemptPolicy,
    FailureOutcome,
    QuotaOutcome,
    RateLimitPolicy,
)
from app.identity.infrastructure.models import AuthThrottle as AuthThrottleRow


class SqlAuthThrottle:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _locked_row(
        self, key: str, *, now: datetime
    ) -> AuthThrottleRow:
        """确保 key 有行并锁住它（事务级行锁，提交/回滚时释放）。"""
        await self.session.execute(
            pg_insert(AuthThrottleRow)
            .values(
                key=key,
                failures=0,
                window_started_at=now,
                locked_until=None,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=[AuthThrottleRow.key])
        )
        return (
            await self.session.execute(
                select(AuthThrottleRow)
                .where(AuthThrottleRow.key == key)
                .with_for_update()
            )
        ).scalar_one()

    async def locked_until(self, key: str, *, now: datetime) -> datetime | None:
        value = (
            await self.session.execute(
                select(AuthThrottleRow.locked_until).where(AuthThrottleRow.key == key)
            )
        ).scalar_one_or_none()
        if value is None or value <= now:
            return None
        return value

    async def record_failure(
        self, key: str, *, policy: AttemptPolicy, now: datetime
    ) -> FailureOutcome:
        row = await self._locked_row(key, now=now)
        if row.locked_until is not None and row.locked_until > now:
            # 已锁定：不再累加（并发下后到的失败请求都按 429 走）
            return FailureOutcome(
                failures=row.failures, locked_until=row.locked_until, counted=False
            )
        window_floor = now - timedelta(minutes=policy.window_minutes)
        lock_expired = row.locked_until is not None and row.locked_until <= now
        if row.window_started_at <= window_floor or lock_expired:
            row.failures = 1
            row.window_started_at = now
        else:
            row.failures += 1
        if row.failures >= policy.max_attempts:
            row.locked_until = now + timedelta(minutes=policy.lock_minutes)
        else:
            row.locked_until = None
        row.updated_at = now
        await self.session.flush()
        return FailureOutcome(
            failures=row.failures, locked_until=row.locked_until, counted=True
        )

    async def consume(
        self, key: str, *, policy: RateLimitPolicy, now: datetime
    ) -> QuotaOutcome:
        row = await self._locked_row(key, now=now)
        window_floor = now - timedelta(minutes=policy.window_minutes)
        if row.window_started_at <= window_floor:
            row.failures = 0
            row.window_started_at = now
        if row.failures < policy.limit:
            row.failures += 1
            allowed = True
        else:
            # 已超限：计数封顶，不再无限增长
            allowed = False
        row.updated_at = now
        await self.session.flush()
        retry_after = 0
        if not allowed:
            window_end = row.window_started_at + timedelta(minutes=policy.window_minutes)
            retry_after = max(1, math.ceil((window_end - now).total_seconds()))
        return QuotaOutcome(
            allowed=allowed,
            used=row.failures,
            limit=policy.limit,
            retry_after_seconds=retry_after,
        )

    async def clear(self, key: str) -> None:
        await self.session.execute(
            delete(AuthThrottleRow).where(AuthThrottleRow.key == key)
        )
