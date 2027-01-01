"""缺口记录器（P3.3）：独立事务写 `market_data_gap`，写失败不拖垮采集。

为什么独立 session：采集任务自己的事务可能因为上游异常回滚，缺口要留下；
为什么写失败只告警：缺口是「可见性」，不能反过来成为新的失败源。
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.marketdata.domain.gap import GAP_ERROR_TYPES
from app.marketdata.infrastructure.models import MarketDataGap
from app.shared.events.domain.models import NewEvent
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_utc

logger = logging.getLogger(__name__)


class SqlGapRecorder:
    """Postgres 实现；`record` 返回 True 表示本轮首次出现（发 data_gap 事件）。"""

    def __init__(self, *, scope=session_scope) -> None:
        self._scope = scope

    async def record(
        self,
        *,
        trade_date: date,
        data_point: str,
        error_type: str,
        code: str = "",
        source: str = "",
        detail: dict[str, Any] | None = None,
        trace_id: str = "",
        now: datetime | None = None,
        reopen: bool = True,
    ) -> bool:
        at = now or now_utc()
        kind = error_type if error_type in GAP_ERROR_TYPES else "all_sources_failed"
        values = {
            "trade_date": trade_date,
            "data_point": data_point,
            "code": code,
            "source": source,
            "error_type": kind,
            "attempts": 1,
            "first_seen_at": at,
            "last_seen_at": at,
            "resolved_at": None,
            "detail": detail or {},
            "trace_id": trace_id,
        }
        try:
            async with self._scope() as session:
                base = pg_insert(MarketDataGap).values(**values)
                conflict_set: dict[str, Any] = {
                    "attempts": MarketDataGap.attempts + 1,
                    "error_type": base.excluded.error_type,
                    "last_seen_at": base.excluded.last_seen_at,
                    "resolved_at": None,
                    "detail": base.excluded.detail,
                }
                stmt = base.on_conflict_do_update(
                    constraint="uq_market_data_gap",
                    set_=conflict_set,
                    # 第 7 轮评审 §3：`reopen=False` 的写入方（如读侧未取尽）只
                    # 在「无行 / 行未收口」时新建或累加；行已 resolve 则 DO NOTHING
                    # （不重开、不 +attempts、不发事件），随后仅更新留痕字段。
                    # DO UPDATE 的过滤必须走 `where=` 参数——on_conflict 返回的
                    # Insert 对象没有 `.where()` 链式方法（SQLAlchemy 2.0 实测）。
                    where=(
                        None
                        if reopen
                        else MarketDataGap.resolved_at.is_(None)
                    ),
                )
                result = await session.execute(
                    stmt.returning(MarketDataGap.attempts, MarketDataGap.id)
                )
                row = result.one_or_none()
                if row is None:
                    # 走到这里 = reopen=False 且同键行已 resolve：只留痕不重开。
                    await session.execute(
                        update(MarketDataGap)
                        .where(
                            MarketDataGap.trade_date == trade_date,
                            MarketDataGap.data_point == data_point,
                            MarketDataGap.code == code,
                            MarketDataGap.source == source,
                            MarketDataGap.resolved_at.is_not(None),
                        )
                        .values(
                            error_type=kind,
                            last_seen_at=at,
                            detail=detail or {},
                        )
                    )
                    await session.commit()
                    return False
                attempts = row[0]
                if attempts == 1:
                    await SqlEventStore(session).append(
                        NewEvent(
                            type="system.data_gap",
                            subject_type="datasource",
                            subject_id=source or data_point,
                            payload={
                                "trade_date": trade_date.isoformat(),
                                "data_point": data_point,
                                "code": code,
                                "error_type": kind,
                                "sources_tried": (detail or {}).get("sources_tried", []),
                                "last_ok_at": (detail or {}).get("last_ok_at"),
                                "served_from": (detail or {}).get("served_from"),
                            },
                            dedupe_key=f"gap:{trade_date.isoformat()}:{data_point}:{code}",
                            origin="scheduler",
                            as_of=at,
                        )
                    )
                await session.commit()
            return attempts == 1
        except Exception:
            logger.warning(
                "写 market_data_gap 失败（%s/%s/%s），采集继续",
                trade_date,
                data_point,
                code,
                exc_info=True,
            )
            return False

    async def resolve(
        self,
        *,
        trade_date: date,
        data_point: str,
        code: str = "",
        now: datetime | None = None,
    ) -> int:
        at = now or now_utc()
        try:
            async with self._scope() as session:
                result = await session.execute(
                    update(MarketDataGap)
                    .where(
                        MarketDataGap.trade_date == trade_date,
                        MarketDataGap.data_point == data_point,
                        MarketDataGap.code == code,
                        MarketDataGap.resolved_at.is_(None),
                    )
                    .values(resolved_at=at)
                )
                resolved = int(result.rowcount or 0)
                if resolved:
                    await SqlEventStore(session).append(
                        NewEvent(
                            type="system.source_recovered",
                            subject_type="datasource",
                            subject_id=data_point,
                            payload={
                                "trade_date": trade_date.isoformat(),
                                "data_point": data_point,
                                "code": code,
                                "resolved_at": at.isoformat(),
                                "served_from": "scheduled_sync",
                            },
                            dedupe_key=(
                                f"gap-recovered:{trade_date.isoformat()}:{data_point}:{code}"
                            ),
                            origin="scheduler",
                            as_of=at,
                        )
                    )
                await session.commit()
                return resolved
        except Exception:
            logger.warning(
                "回填 market_data_gap.resolved_at 失败（%s/%s/%s）",
                trade_date,
                data_point,
                code,
                exc_info=True,
            )
            return 0

    async def has_open(
        self,
        *,
        trade_date: date,
        data_point: str,
        code: str = "",
    ) -> bool:
        """该数据点当天是否有未解决缺口行（只读，不加锁、不改行）。

        查询失败返回 False 会放行「已完整」误判，与 `record` 的容错方向相反——
        这里宁可抛错让调用方按「未知」保守处理：窗口轮询/落库判定拿不准时必须
        继续补采，而不是静默当完成（`SyncLhb` / `CollectAuction` 捕获后按未完成走）。
        """
        async with self._scope() as session:
            found = await session.execute(
                select(MarketDataGap.id)
                .where(
                    MarketDataGap.trade_date == trade_date,
                    MarketDataGap.data_point == data_point,
                    MarketDataGap.code == code,
                    MarketDataGap.resolved_at.is_(None),
                )
                .limit(1)
            )
            return found.first() is not None

    async def purge(
        self, *, retention_days: int = 30, now: datetime | None = None
    ) -> int:
        """只删「已解决且超过保留天数」的行；未解决行永不自动删。"""
        cutoff = (now or now_utc()) - timedelta(days=max(1, retention_days))
        try:
            async with self._scope() as session:
                result = await session.execute(
                    delete(MarketDataGap).where(
                        MarketDataGap.resolved_at.is_not(None),
                        MarketDataGap.resolved_at < cutoff,
                    )
                )
                await session.commit()
                return int(result.rowcount or 0)
        except Exception:
            logger.warning("清理 market_data_gap 失败", exc_info=True)
            return 0
