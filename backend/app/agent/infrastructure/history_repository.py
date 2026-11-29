"""历史时间线的 PostgreSQL 实现：`run_record ∪ event` 在 SQL 里合并、排序、分页。

为什么用 `UNION ALL` 而不是「两边各查 200 条再在 Python 里排」：
- 分页要**真分页**（`fact.pagination` 的 total 必须准），Python 合并只能给窗口内的假总数；
- 归属过滤先由 API 层确认（`GetMyAgent`），这里只按 `agent_id` 取数，不接收任何客户端可伪造的 id。

「该 agent 相关的事件」= 两类并集：
1. `event.subject_type='agent' AND subject_id=<id>`（关于它的事件）；
2. `wake_queue.agent_id=<id>` 对应的事件（投递给它、把它叫醒的事件）。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import and_, func, literal, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.history import (
    AgentHistoryPort,
    HistoryEntry,
    HistoryKind,
    HistorySummary,
)
from app.shared.events.domain.models import EventRecord, RunRecord
from app.shared.events.infrastructure.models import Event, WakeQueue
from app.shared.events.infrastructure.models import RunRecord as RunRecordRow
from app.shared.events.infrastructure.sql_store import SqlEventStore


def _wake_id(session_id: str) -> int | None:
    prefix, _, raw = (session_id or "").partition(":")
    if prefix != "wake" or not raw.isdigit():
        return None
    return int(raw)


class SqlAgentHistoryRepository(AgentHistoryPort):
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # -- 查询构造 ---------------------------------------------------------

    def _timeline(self, agent_id: UUID):
        """两张表统一成 `(source, source_id, at)`，供排序 / 分页 / 计数共用。"""
        run_q = select(
            literal(HistoryKind.RUN.value).label("source"),
            RunRecordRow.id.label("source_id"),
            RunRecordRow.started_at.label("at"),
        ).where(RunRecordRow.agent_id == agent_id)

        wake_event_ids = select(WakeQueue.event_id).where(WakeQueue.agent_id == agent_id)
        event_q = select(
            literal(HistoryKind.EVENT.value).label("source"),
            Event.id.label("source_id"),
            Event.as_of.label("at"),
        ).where(
            or_(
                and_(Event.subject_type == "agent", Event.subject_id == str(agent_id)),
                Event.id.in_(wake_event_ids),
            )
        )
        return union_all(run_q, event_q).subquery("agent_history")

    # -- 读取 -------------------------------------------------------------

    async def page(
        self, agent_id: UUID, *, offset: int, limit: int
    ) -> tuple[list[HistoryEntry], int]:
        timeline = self._timeline(agent_id)
        total = int(
            (
                await self.session.execute(
                    select(func.count()).select_from(timeline)
                )
            ).scalar_one()
            or 0
        )
        rows = (
            await self.session.execute(
                select(timeline.c.source, timeline.c.source_id, timeline.c.at)
                .order_by(
                    timeline.c.at.desc(),
                    timeline.c.source_id.desc(),
                    timeline.c.source.desc(),
                )
                .offset(offset)
                .limit(limit)
            )
        ).all()

        run_ids = [row.source_id for row in rows if row.source == HistoryKind.RUN.value]
        event_ids = [row.source_id for row in rows if row.source == HistoryKind.EVENT.value]

        store = SqlEventStore(self.session)
        runs: dict[int, RunRecord] = {
            run.id: run for run in await store.list_runs_by_ids(run_ids)
        }
        events: dict[int, EventRecord] = {
            event.id: event for event in await store.list_events_by_ids(event_ids)
        }
        triggers = await self._triggers(run_ids, runs)

        entries: list[HistoryEntry] = []
        for row in rows:
            if row.source == HistoryKind.RUN.value:
                run = runs.get(row.source_id)
                if run is None:  # 并发删除：跳过而不是伪造一条
                    continue
                entries.append(
                    HistoryEntry(
                        kind=HistoryKind.RUN,
                        at=run.started_at,
                        run=run,
                        trigger=triggers.get(run.id),
                    )
                )
            else:
                event = events.get(row.source_id)
                if event is None:
                    continue
                entries.append(HistoryEntry(kind=HistoryKind.EVENT, at=event.as_of, event=event))
        return entries, total

    async def _triggers(
        self, run_ids: list[int], runs: dict[int, RunRecord]
    ) -> dict[int, EventRecord]:
        """运行 → 唤醒 → 源事件：补齐「为什么被叫醒」。"""
        wake_by_run: dict[int, int] = {}
        for run_id in run_ids:
            run = runs.get(run_id)
            wake_id = _wake_id(run.session_id) if run is not None else None
            if wake_id is not None:
                wake_by_run[run_id] = wake_id
        if not wake_by_run:
            return {}
        rows = (
            await self.session.execute(
                select(WakeQueue.id, WakeQueue.event_id).where(
                    WakeQueue.id.in_(list(wake_by_run.values()))
                )
            )
        ).all()
        event_by_wake = {row.id: row.event_id for row in rows}
        event_ids = sorted({event_id for event_id in event_by_wake.values() if event_id})
        events = {
            event.id: event
            for event in await SqlEventStore(self.session).list_events_by_ids(event_ids)
        }
        return {
            run_id: events[wake_event_id]
            for run_id, wake_id in wake_by_run.items()
            if (wake_event_id := event_by_wake.get(wake_id)) in events
        }

    async def summary(self, agent_id: UUID) -> HistorySummary:
        timeline = self._timeline(agent_id)
        total, latest_at = (
            await self.session.execute(
                select(func.count(), func.max(timeline.c.at)).select_from(timeline)
            )
        ).one()
        return HistorySummary(total=int(total or 0), latest_at=latest_at)
