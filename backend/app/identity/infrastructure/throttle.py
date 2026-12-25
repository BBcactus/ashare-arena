"""`AuthThrottlePort` 的 PostgreSQL 实现（VULN-05）。

并发正确性：每个 key 一行，先 `INSERT ... ON CONFLICT DO NOTHING` 保证行存在，
再 `SELECT ... FOR UPDATE` 锁行，在 Python 里按规则推进计数后 `flush`。
行锁持有到事务提交，所以同一 key 的「读计数 → 加一 → 判锁」跨请求/跨进程串行，
不会出现两个并发请求都读到 4 然后各自写 1 的情况。

调用方必须提交事务才算数（见各用例在抛错前的 `commit()`）——异常会把当前事务回滚。
"""
from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.domain.throttle import (
    AttemptPolicy,
    FailureOutcome,
    QuotaOutcome,
    RateLimitPolicy,
)
from app.identity.infrastructure.models import AuthThrottle as AuthThrottleRow

#: 单批删除语句：按 `ctid` 定向删（子查询每批只取 LIMIT 行）。
#:
#: 不用 `key IN (SELECT key ... LIMIT n)`：文本主键的 semi-join 在 10 万行表上会退化成
#: 几十秒（实测一批 1000 行 >76s 未完成）。`ctid` 是行物理地址，PG 直接按 Tid 删，
#: 每批是「扫一遍选出 n 行 + 定点删 n 行」，耗时与批大小线性相关。
_BATCH_DELETE = text(
    "DELETE FROM auth_throttle "
    "WHERE ctid IN ("
    "    SELECT ctid FROM auth_throttle "
    "     WHERE updated_at < :cutoff "
    "       AND (locked_until IS NULL OR locked_until <= :now) "
    "     LIMIT :batch_size"
    ")"
)

#: 单批删除行数上限。30 万行的表一次无界 DELETE 会把行锁与 undo 撑到不可控：
#: 实测删 20 万行 154ms、行锁持到整条事务提交、表体积不回收。按 1000 一批，
#: 每批独立提交，锁窗口缩到毫秒级，批间让出事件循环。
DEFAULT_CLEANUP_BATCH_SIZE = 1000

#: 单次清扫最多删几批。清扫跑在登录/注册请求路径上（`_maybe_cleanup`），表很大时
#: 「一万行一批删到空」会把某一个请求拖成数十秒。封顶后本轮删不完的过期行留到下一次
#: 触发（默认间隔 10 分钟），宁可维护慢几轮，也不让单个请求替全表买单。
DEFAULT_CLEANUP_MAX_BATCHES = 50


@dataclass(frozen=True, slots=True)
class CleanupResult:
    """一次保留期清扫的结果：删了多少行、分了几批。"""

    deleted: int
    batches: int


class SqlAuthThrottle:
    #: 进程级「上次清扫时间」；清扫只是节流表维护，重复执行安全，不需要分布式锁。
    _last_cleanup_monotonic: float = 0.0

    def __init__(
        self,
        session: AsyncSession,
        *,
        retention_hours: float = 24.0,
        cleanup_interval_seconds: float = 600.0,
        cleanup_batch_size: int = DEFAULT_CLEANUP_BATCH_SIZE,
        cleanup_max_batches: int = DEFAULT_CLEANUP_MAX_BATCHES,
        defer_cleanup: bool = False,
    ) -> None:
        self.session = session
        self.retention_hours = retention_hours
        self.cleanup_interval_seconds = cleanup_interval_seconds
        # 调用点进入本对象时**已有业务写入**（如 refresh 重用路径先撤销+审计再计数）：
        # 置 True 关掉 `record_failure`/`consume` 里的机会式清扫，否则 `cleanup_expired`
        # 的 `commit()` 会把半截业务事务提前提交——计数写入随后失败就留下「撤销与审计已
        # 落库、计数没落」的分裂态。清扫让给 login/register 这类「进路由尚无业务写入」
        # 的调用点；节流表因此可能晚几个请求才被清，保留期 24h 下无正确性影响。
        self.defer_cleanup = defer_cleanup
        # 0/负数退回默认：配置写错不该让清扫变成无界 DELETE 或除零。
        self.cleanup_batch_size = (
            cleanup_batch_size if cleanup_batch_size > 0 else DEFAULT_CLEANUP_BATCH_SIZE
        )
        self.cleanup_max_batches = (
            cleanup_max_batches
            if cleanup_max_batches > 0
            else DEFAULT_CLEANUP_MAX_BATCHES
        )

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

    async def cleanup_expired(self, *, now: datetime) -> CleanupResult:
        """分批删除超过保留期、且当前不在锁定期内的节流行。

        **有界批次**：每批最多 `cleanup_batch_size` 行，按 `ctid` 定向取候选
        （`DELETE ... WHERE ctid IN (SELECT ctid ... LIMIT n)`）。每批单独 `commit()`，
        所以行锁只持到该批结束；批间 `await asyncio.sleep(0)` 让出事件循环，避免一次
        清扫把请求处理卡住。

        **总批次封顶**：单次最多删 `cleanup_max_batches` 批（默认 50，即 5 万行），
        删不完的过期行留给下一次触发。清扫在请求路径上，不能让某个登录请求替整张
        大表买单。

        **退出条件是「删到 0 行」或触顶，不是「本批没满」**：并发写入可能让某批实际
        行数少于批大小（选中的行已被别的会话更新/删除），若按「没满 = 删完了」收尾，
        会把大量过期行留到下一个 600s 窗口（评审实测 6000 行只删了 599）。所以多探一批
        空结果才收尾；`{deleted, batches}` 的 `batches` 只计非空批，不保证一次清空。

        并发安全：`DELETE` 与业务写入走 PostgreSQL 行级锁；命中一条正被
        `SELECT ... FOR UPDATE` 或刚更新为活跃的行时，Postgres 会等锁后按最新
        版本重新判断 WHERE（READ COMMITTED），不会误删活跃 key。多个实例同时清扫
        只是重复执行同一条幂等条件，最多浪费一批扫描。

        失败不吞：数据库报错（例如与并发写入互相等锁被 PG 杀掉一边）会按原异常抛出，
        该请求 500。这是有意的——吞掉数据库错误会让节流静默失效，比一次 500 更危险；
        下一轮触发会自动续删。

        调用方约定：本方法**会提交事务**，因此只应在 `record_failure` / `consume`
        开头（该 session 尚未有业务写入）被调用——见 `_maybe_cleanup`。若把它挪到
        业务写入之后，会把半截业务事务一起提交，那是 bug。调用点进入本对象时已有
        业务写入的（refresh 重用路径），构造时传 `defer_cleanup=True` 关掉机会式清扫。

        保留期必须大于最长窗口/锁定时间；默认 24h 远大于 15m 默认值。
        """
        cutoff = now - timedelta(hours=self.retention_hours)
        deleted = 0
        batches = 0
        while True:
            result = await self.session.execute(
                _BATCH_DELETE,
                {
                    "cutoff": cutoff,
                    "now": now,
                    "batch_size": self.cleanup_batch_size,
                },
            )
            rows = int(getattr(result, "rowcount", 0) or 0)
            if rows == 0:
                # 没有可删的行：不提交空事务，直接收尾。
                break
            await self.session.commit()
            deleted += rows
            batches += 1
            if batches >= self.cleanup_max_batches:
                break
            await asyncio.sleep(0)
        return CleanupResult(deleted=deleted, batches=batches)

    async def _maybe_cleanup(self, *, now: datetime) -> None:
        if self.defer_cleanup:
            return
        if self.cleanup_interval_seconds <= 0:
            await self.cleanup_expired(now=now)
            return
        elapsed = time.monotonic() - type(self)._last_cleanup_monotonic
        if elapsed < self.cleanup_interval_seconds:
            return
        # 先占坑再执行：两个并发请求最多都扫一次，不会形成每请求扫表。
        type(self)._last_cleanup_monotonic = time.monotonic()
        await self.cleanup_expired(now=now)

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
        await self._maybe_cleanup(now=now)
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
        await self._maybe_cleanup(now=now)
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
