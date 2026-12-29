"""运维探针：后台任务报错 / 长事务 / 唤醒积压 / 未收口缺口。

四条都只读系统目录与自有运维表，不碰业务数据；每次巡检跑一次，20 个查询以内。
时间口径统一用北京时间的 tz-aware 值（列本身是 timestamptz）。
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.kernel.time import now_cn
from app.system.domain.daily_health import (
    LONG_TX_WARN_SECONDS,
    WAKE_STALE_MINUTES,
    LongTransactions,
    OpenGaps,
    OpsSnapshot,
    TaskRunFailure,
    WakeBacklog,
)

#: 后台任务只看近 24h 的 error，按任务聚合后取报错最多的前 N 个。
_TASK_FAILURE_LIMIT = 10


class SqlOpsProbe:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def snapshot(self) -> OpsSnapshot:
        now = now_cn()
        return OpsSnapshot(
            task_failures=await self._task_failures(now),
            long_transactions=await self._long_transactions(),
            wake_backlog=await self._wake_backlog(),
            open_gaps=await self._open_gaps(),
        )

    async def _task_failures(self, now) -> tuple[TaskRunFailure, ...]:
        since = now - timedelta(hours=24)
        rows = (
            await self._session.execute(
                text(
                    """
                    SELECT task_name,
                           count(*) AS errors,
                           max(started_at) AS last_started_at,
                           (array_agg(error ORDER BY started_at DESC))[1] AS last_error
                    FROM task_run
                    WHERE status = 'error' AND started_at >= :since
                    GROUP BY task_name
                    ORDER BY errors DESC
                    LIMIT :limit
                    """
                ),
                {"since": since, "limit": _TASK_FAILURE_LIMIT},
            )
        ).mappings()
        return tuple(
            TaskRunFailure(
                task_name=row["task_name"],
                error_count=int(row["errors"]),
                last_started_at=row["last_started_at"],
                last_error=row["last_error"],
            )
            for row in rows
        )

    async def _long_transactions(self) -> LongTransactions:
        row = (
            await self._session.execute(
                text(
                    """
                    SELECT count(*) AS count,
                           coalesce(
                               max(extract(epoch FROM now() - xact_start))::int, 0
                           ) AS max_seconds,
                           (array_agg(left(query, 120) ORDER BY xact_start))[1]
                               AS sample_query
                    FROM pg_stat_activity
                    WHERE datname = current_database()
                      AND state = 'idle in transaction'
                      AND xact_start IS NOT NULL
                      AND now() - xact_start > make_interval(secs => :threshold)
                    """
                ),
                {"threshold": float(LONG_TX_WARN_SECONDS)},
            )
        ).mappings().one()
        return LongTransactions(
            count=int(row["count"]),
            max_seconds=int(row["max_seconds"] or 0),
            sample_query=row["sample_query"],
        )

    async def _wake_backlog(self) -> WakeBacklog:
        row = (
            await self._session.execute(
                text(
                    """
                    SELECT count(*) FILTER (WHERE status = 'queued') AS queued,
                           count(*) FILTER (
                               WHERE status = 'queued'
                                 AND created_at < now() - make_interval(mins => :stale)
                           ) AS queued_stale,
                           count(*) FILTER (WHERE status = 'running') AS running,
                           count(*) FILTER (WHERE status = 'dead') AS dead
                    FROM wake_queue
                    """
                ),
                {"stale": WAKE_STALE_MINUTES},
            )
        ).mappings().one()
        return WakeBacklog(
            queued=int(row["queued"] or 0),
            queued_stale=int(row["queued_stale"] or 0),
            running=int(row["running"] or 0),
            dead=int(row["dead"] or 0),
        )

    async def _open_gaps(self) -> OpenGaps:
        row = (
            await self._session.execute(
                text(
                    """
                    SELECT count(*) AS total,
                           count(*) FILTER (
                               WHERE error_type = 'all_sources_failed'
                           ) AS all_sources_failed,
                           min(first_seen_at) AS oldest_first_seen
                    FROM market_data_gap
                    WHERE resolved_at IS NULL
                    """
                )
            )
        ).mappings().one()
        return OpenGaps(
            total=int(row["total"] or 0),
            all_sources_failed=int(row["all_sources_failed"] or 0),
            oldest_first_seen=row["oldest_first_seen"],
        )
