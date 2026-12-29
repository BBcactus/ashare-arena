"""源级健康的 SQL 仓储与内存存储重导出（P2）。

`market_source_health` 的唯一写入口是 `SqlSourceHealthRepository.flush()`：它接收
`SourceHealthStore` 攒下的脏行，一次性 `INSERT ... ON CONFLICT DO UPDATE` 回去。
路由器读的是内存快照，不查库；管理后台读的是这张表（允许短暂落后，见模型注释）。
"""
from __future__ import annotations

from collections.abc import Callable, Sequence

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import ProgrammingError

from app.marketdata.domain.source_health import (
    DEFAULT_COOLDOWN_SECONDS,
    DEFAULT_FAILURE_THRESHOLD,
    DEFAULT_RECOVER_SUCCESSES,
    DEFAULT_TTL_SECONDS,
    HealthTransition,
    InMemorySourceHealthStore,
    SourceHandle,
    SourceHealth,
    SourceProbePort,
    SourceStatus,
)
from app.marketdata.infrastructure.models import MarketSourceHealth
from app.shared.infra.db import session_scope
from app.shared.kernel.data_capability import DataCapability


def _to_row_values(row: SourceHealth) -> dict[str, object]:
    return {
        "source": row.source,
        "capability": str(row.capability),
        "status": row.status,
        "consecutive_failures": row.consecutive_failures,
        "consecutive_successes": row.consecutive_successes,
        "latency_ms_ewma": row.latency_ms_ewma,
        "last_ok_at": row.last_ok_at,
        "last_error_at": row.last_error_at,
        "last_error_kind": row.last_error_kind,
        "cooldown_until": row.cooldown_until,
        "last_probe_at": row.last_probe_at,
        "last_switch_at": row.last_switch_at,
        "switches_24h": row.switches_24h,
        "detail": row.detail,
    }


def _to_model(row) -> SourceHealth | None:
    try:
        capability = DataCapability(row.capability)
    except ValueError:
        # 目录里已经删掉的能力：这行是历史残留，读回来会造出一个非枚举的 capability，
        # 后续 `capability.value` 直接炸。跳过它，下次 flush 也不会再写。
        return None
    return SourceHealth(
        source=row.source,
        capability=capability,
        status=row.status,
        consecutive_failures=row.consecutive_failures,
        consecutive_successes=row.consecutive_successes,
        latency_ms_ewma=row.latency_ms_ewma,
        last_ok_at=row.last_ok_at,
        last_error_at=row.last_error_at,
        last_error_kind=row.last_error_kind,
        cooldown_until=row.cooldown_until,
        last_probe_at=row.last_probe_at,
        last_switch_at=row.last_switch_at,
        switches_24h=row.switches_24h,
        detail=row.detail,
        updated_at=row.updated_at,
    )


class SqlSourceHealthRepository:
    """`market_source_health` 的读写适配器（只被 store 调用）。"""

    def __init__(self, session_factory: Callable[..., object] = session_scope) -> None:
        self._session_factory = session_factory

    async def load(self) -> list[SourceHealth]:
        async with self._session_factory() as session:  # type: ignore[attr-defined]
            try:
                result = await session.execute(select(MarketSourceHealth))
            except ProgrammingError:
                # 迁移没跑（表不存在）：进程内从 unknown 起，不阻塞启动
                return []
            return [
                model for row in result.scalars() if (model := _to_model(row)) is not None
            ]

    async def flush(self, rows: Sequence[SourceHealth]) -> int:
        if not rows:
            return 0
        values = [_to_row_values(row) for row in rows]
        statement = pg_insert(MarketSourceHealth).values(values)
        statement = statement.on_conflict_do_update(
            index_elements=["source", "capability"],
            set_={
                "status": statement.excluded.status,
                "consecutive_failures": statement.excluded.consecutive_failures,
                "consecutive_successes": statement.excluded.consecutive_successes,
                "latency_ms_ewma": statement.excluded.latency_ms_ewma,
                "last_ok_at": statement.excluded.last_ok_at,
                "last_error_at": statement.excluded.last_error_at,
                "last_error_kind": statement.excluded.last_error_kind,
                "cooldown_until": statement.excluded.cooldown_until,
                "last_probe_at": statement.excluded.last_probe_at,
                "last_switch_at": statement.excluded.last_switch_at,
                "switches_24h": statement.excluded.switches_24h,
                "detail": statement.excluded.detail,
                "updated_at": statement.excluded.updated_at,
            },
        )
        async with self._session_factory() as session:  # type: ignore[attr-defined]
            await session.execute(statement)
            await session.commit()
        return len(values)


__all__ = [
    "DEFAULT_COOLDOWN_SECONDS",
    "DEFAULT_FAILURE_THRESHOLD",
    "DEFAULT_RECOVER_SUCCESSES",
    "DEFAULT_TTL_SECONDS",
    "HealthTransition",
    "InMemorySourceHealthStore",
    "SourceHandle",
    "SourceHealth",
    "SourceProbePort",
    "SourceStatus",
    "SqlSourceHealthRepository",
]
