"""`EventStorePort` 的 PostgreSQL 实现（事件中枢）。

只做「领域对象 ↔ ORM 行」搬运与并发原语，不写业务判断：
- 幂等：`event.dedupe_key` unique + `ON CONFLICT DO NOTHING RETURNING`，
  冲突时回查已存在行（at-least-once 投递，重复发布不重复入队）；
- 认领：`FOR UPDATE SKIP LOCKED`，多 worker 并发不重复投递；
- 事务边界由调用方控制（`commit()`）。
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.events.domain.catalog import severity_of
from app.shared.events.domain.models import (
    EventRecord,
    NewEvent,
    RunRecord,
    WakeItem,
    WakePolicyRecord,
)
from app.shared.events.infrastructure.models import (
    Event,
    WakePolicy,
    WakeQueue,
)
from app.shared.events.infrastructure.models import (
    RunRecord as RunRecordRow,
)
from app.shared.kernel.time import now_utc
from app.shared.kernel.trace import ensure_trace_id


def _event(row: Event) -> EventRecord:
    return EventRecord(
        id=row.id,
        type=row.type,
        severity=int(row.severity),
        subject_type=row.subject_type,
        subject_id=row.subject_id,
        payload=dict(row.payload or {}),
        dedupe_key=row.dedupe_key,
        origin=row.origin,
        trace_id=row.trace_id or "",
        as_of=row.as_of,
        created_at=row.created_at,
    )


def _policy(row: WakePolicy) -> WakePolicyRecord:
    on = row.subscribe_on
    return WakePolicyRecord(
        agent_id=row.agent_id,
        subscribe_on=list(on) if isinstance(on, list) else [],
        subscribe_where=dict(row.subscribe_where or {}),
        priority=int(row.priority),
        budget=dict(row.budget or {}),
    )


def _wake(row: WakeQueue) -> WakeItem:
    return WakeItem(
        id=row.id,
        agent_id=row.agent_id,
        event_id=row.event_id,
        priority=int(row.priority),
        status=row.status,
        attempts=int(row.attempts),
        run_after=row.run_after,
        claimed_at=row.claimed_at,
        created_at=row.created_at,
    )


def _run(row: RunRecordRow) -> RunRecord:
    return RunRecord(
        id=row.id,
        agent_id=row.agent_id,
        session_id=row.session_id,
        state=row.state,
        outcome=row.outcome,
        token_used=int(row.token_used),
        started_at=row.started_at,
        ended_at=row.ended_at,
        origin=row.origin or "",
        access=row.access or "held",
    )


class SqlEventStore:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def commit(self) -> None:
        await self.session.commit()

    # ------------------------------------------------------------------ 事件

    async def append(self, event: NewEvent) -> tuple[EventRecord, bool]:
        stmt = (
            pg_insert(Event)
            .values(
                type=event.type,
                severity=(
                    event.severity
                    if event.severity is not None
                    else severity_of(event.type)
                ),
                subject_type=event.subject_type,
                subject_id=event.subject_id,
                payload=event.payload,
                dedupe_key=event.dedupe_key,
                origin=event.origin,
                # 审计要求「全程带 trace_id」（docs/observability.md）：没给就生成一个，
                # 不写 null（event.trace_id 是 NOT NULL）。
                trace_id=event.trace_id or ensure_trace_id(),
                as_of=event.as_of or now_utc(),
            )
            .on_conflict_do_nothing(index_elements=[Event.dedupe_key])
            .returning(Event)
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        if row is not None:
            return _event(row), True
        existing = await self.session.execute(
            select(Event).where(Event.dedupe_key == event.dedupe_key)
        )
        return _event(existing.scalar_one()), False

    async def get_event(self, event_id: int) -> EventRecord | None:
        row = await self.session.get(Event, event_id)
        return _event(row) if row is not None else None

    async def list_events(
        self,
        *,
        types: Sequence[str] | None = None,
        subject_type: str | None = None,
        subject_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[EventRecord]:
        stmt = select(Event).order_by(Event.id.desc())
        if types:
            stmt = stmt.where(Event.type.in_(list(types)))
        if subject_type:
            stmt = stmt.where(Event.subject_type == subject_type)
        if subject_id:
            stmt = stmt.where(Event.subject_id == subject_id)
        if since:
            stmt = stmt.where(Event.created_at >= since)
        if until:
            stmt = stmt.where(Event.created_at <= until)
        rows = (await self.session.execute(stmt.limit(limit).offset(offset))).scalars()
        return [_event(r) for r in rows]

    async def list_events_by_ids(self, ids: Sequence[int]) -> list[EventRecord]:
        if not ids:
            return []
        stmt = select(Event).where(Event.id.in_(list(ids))).order_by(Event.id.desc())
        rows = (await self.session.execute(stmt)).scalars()
        return [_event(r) for r in rows]

    async def list_events_by_trace(
        self, trace_id: str, limit: int = 100
    ) -> list[EventRecord]:
        if not trace_id:
            return []
        stmt = (
            select(Event)
            .where(Event.trace_id == trace_id)
            .order_by(Event.id.asc())
            .limit(limit)
        )
        rows = (await self.session.execute(stmt)).scalars()
        return [_event(r) for r in rows]

    async def count_events(
        self,
        *,
        types: Sequence[str] | None = None,
        origin: str | None = None,
        since: datetime | None = None,
    ) -> int:
        stmt = select(func.count()).select_from(Event)
        if types:
            stmt = stmt.where(Event.type.in_(list(types)))
        if origin:
            stmt = stmt.where(Event.origin == origin)
        if since:
            stmt = stmt.where(Event.created_at >= since)
        return int((await self.session.execute(stmt)).scalar_one())

    # ------------------------------------------------------------------ 订阅
    async def list_policies(
        self, *, agent_ids: Sequence[int] | None = None
    ) -> list[WakePolicyRecord]:
        stmt = select(WakePolicy)
        if agent_ids:
            stmt = stmt.where(WakePolicy.agent_id.in_(list(agent_ids)))
        rows = (await self.session.execute(stmt)).scalars()
        return [_policy(r) for r in rows]

    async def upsert_policy(self, policy: WakePolicyRecord) -> WakePolicyRecord:
        stmt = (
            pg_insert(WakePolicy)
            .values(
                agent_id=policy.agent_id,
                subscribe_on=policy.subscribe_on,
                subscribe_where=policy.subscribe_where,
                priority=policy.priority,
                budget=policy.budget,
            )
            .on_conflict_do_update(
                index_elements=[WakePolicy.agent_id],
                set_={
                    "on": policy.subscribe_on,
                    "where": policy.subscribe_where,
                    "priority": policy.priority,
                    "budget": policy.budget,
                },
            )
            .returning(WakePolicy)
        )
        row = (await self.session.execute(stmt)).scalar_one()
        return _policy(row)

    # ------------------------------------------------------------------ 队列

    async def has_pending_wake(self, agent_id: int, event_type: str) -> bool:
        stmt = (
            select(WakeQueue.id)
            .join(Event, Event.id == WakeQueue.event_id)
            .where(
                WakeQueue.agent_id == agent_id,
                WakeQueue.status == "queued",
                Event.type == event_type,
            )
            .limit(1)
        )
        return (await self.session.execute(stmt)).first() is not None

    async def enqueue_wake(
        self,
        *,
        event_id: int,
        agent_id: int,
        priority: int,
        run_after: datetime | None = None,
    ) -> bool:
        stmt = (
            pg_insert(WakeQueue)
            .values(
                event_id=event_id,
                agent_id=agent_id,
                priority=priority,
                status="queued",
                attempts=0,
                run_after=run_after,
            )
            .on_conflict_do_nothing(index_elements=[WakeQueue.event_id, WakeQueue.agent_id])
            .returning(WakeQueue.id)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none() is not None

    async def count_wakes_since(self, agent_id: int, since: datetime) -> int:
        stmt = (
            select(func.count())
            .select_from(WakeQueue)
            .where(WakeQueue.agent_id == agent_id, WakeQueue.created_at >= since)
        )
        return int((await self.session.execute(stmt)).scalar_one())

    async def claim_wakes(
        self, *, limit: int, now: datetime, agent_id: int | None = None
    ) -> list[WakeItem]:
        # 子查询 + SKIP LOCKED：并发 worker 各拿各的，不互相等锁
        inner = (
            select(WakeQueue.id)
            .where(
                WakeQueue.status == "queued",
                (WakeQueue.run_after.is_(None)) | (WakeQueue.run_after <= now),
            )
            .order_by(WakeQueue.priority, WakeQueue.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        if agent_id is not None:
            inner = inner.where(WakeQueue.agent_id == agent_id)
        ids = list((await self.session.execute(inner)).scalars())
        if not ids:
            return []
        stmt = (
            update(WakeQueue)
            .where(WakeQueue.id.in_(ids))
            .values(status="claimed", claimed_at=now, attempts=WakeQueue.attempts + 1)
            .returning(WakeQueue)
        )
        rows = (await self.session.execute(stmt)).scalars()
        return [_wake(r) for r in rows]

    async def update_wake(
        self,
        wake_id: int,
        *,
        status: str,
        attempts: int | None = None,
        run_after: datetime | None = None,
    ) -> None:
        values: dict = {"status": status}
        if attempts is not None:
            values["attempts"] = attempts
        if run_after is not None:
            values["run_after"] = run_after
        await self.session.execute(
            update(WakeQueue).where(WakeQueue.id == wake_id).values(**values)
        )

    async def list_wakes(
        self,
        *,
        agent_id: int | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[WakeItem]:
        stmt = select(WakeQueue).order_by(WakeQueue.id.desc())
        if agent_id is not None:
            stmt = stmt.where(WakeQueue.agent_id == agent_id)
        if status is not None:
            stmt = stmt.where(WakeQueue.status == status)
        rows = (await self.session.execute(stmt.limit(limit))).scalars()
        return [_wake(r) for r in rows]

    # ---------------------------------------------------------------- 运行账

    async def list_runs(self, agent_id: int, limit: int = 50) -> list[RunRecord]:
        rows = (
            await self.session.execute(
                select(RunRecordRow)
                .where(RunRecordRow.agent_id == agent_id)
                .order_by(RunRecordRow.id.desc())
                .limit(limit)
            )
        ).scalars()
        return [_run(row) for row in rows]

    async def list_runs_by_ids(self, ids: Sequence[int]) -> list[RunRecord]:
        if not ids:
            return []
        rows = (
            await self.session.execute(
                select(RunRecordRow).where(RunRecordRow.id.in_(list(ids)))
            )
        ).scalars()
        return [_run(row) for row in rows]

    async def open_run(
        self,
        *,
        agent_id: int,
        session_id: str,
        origin: str = "",
        access: str = "held",
    ) -> RunRecord:
        row = RunRecordRow(
            agent_id=agent_id,
            session_id=session_id,
            state="running",
            origin=origin,
            access=access,
        )
        self.session.add(row)
        await self.session.flush()
        return _run(row)

    async def close_run(
        self,
        run_id: int,
        *,
        state: str,
        outcome: str | None = None,
        token_used: int = 0,
        ended_at: datetime | None = None,
    ) -> None:
        await self.session.execute(
            update(RunRecordRow)
            .where(RunRecordRow.id == run_id)
            .values(
                state=state,
                outcome=outcome,
                token_used=token_used,
                ended_at=ended_at or now_utc(),
            )
        )

    async def list_running_runs(self, *, older_than: datetime) -> list[RunRecord]:
        stmt = select(RunRecordRow).where(
            RunRecordRow.state == "running", RunRecordRow.started_at <= older_than
        )
        rows = (await self.session.execute(stmt)).scalars()
        return [_run(r) for r in rows]

    async def get_run_by_session(self, session_id: str) -> RunRecord | None:
        stmt = select(RunRecordRow).where(RunRecordRow.session_id == session_id)
        row = (await self.session.execute(stmt)).scalars().first()
        return _run(row) if row is not None else None


async def advisory_lock(session: AsyncSession, key: int) -> None:
    """每 agent 串行唤醒：会话级 advisory lock（`docs/agent-bridge.md` §5）。"""
    await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})
