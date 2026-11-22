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
from typing import Any

from sqlalchemy import (
    ColumnElement,
    and_,
    column,
    delete,
    exists,
    func,
    select,
    table,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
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


# `agent` 表归 identity 域：跨域刻意不加 FK，也不 import 对方的 ORM，
# 只按表名引用 id 列——孤儿判据的 SQL 留在事件中枢这一处。
_AGENT_IDS = table("agent", column("id"))


def _orphan_where(model: Any, agent_column: Any) -> ColumnElement[bool]:
    """`NOT EXISTS (SELECT 1 FROM agent WHERE agent.id = <table>.agent_id)`。

    **不能只看软删**（`status='disabled'` 或未来的 `deleted_at`）：软删的 agent 行还在，
    它的唤醒仍可能被 listener 认领后自己发现「agent 已删」再走 `agent.deleted` 流程；
    只有行真的没了才是孤儿。

    `wake_queue` / `wake_policy` / `run_record` 共用这一份判据（见 `_ORPHAN_TABLES`）：
    三张表都挂在 agent 上，判据分叉就会出现「队列清了、订阅还在」的半清状态。
    `model` 只用于让调用点对齐「判据属于哪张表」，子查询本身只引用 `agent_column`。
    """
    return ~exists(select(_AGENT_IDS.c.id).where(_AGENT_IDS.c.id == agent_column))


# 挂在 agent 上、agent 行没了就该清的三张表。key 是脚本与自检里的表名口径。
_ORPHAN_TABLES: tuple[tuple[str, Any, Any], ...] = (
    ("wake_queue", WakeQueue, WakeQueue.agent_id),
    ("wake_policy", WakePolicy, WakePolicy.agent_id),
    ("run_record", RunRecordRow, RunRecordRow.agent_id),
)


def _purge_agent_wakes_stmt(agent_id: int):
    """删该 agent 的全部唤醒项（所有状态：queued/claimed/running/done/dead）。"""
    return delete(WakeQueue).where(WakeQueue.agent_id == agent_id)


def _purge_agent_policy_stmt(agent_id: int):
    """删该 agent 的订阅声明（`wake_policy` 一个 agent 一行）。"""
    return delete(WakePolicy).where(WakePolicy.agent_id == agent_id)


def _purge_agent_runs_stmt(agent_id: int):
    """删该 agent 的唤醒运行账。"""
    return delete(RunRecordRow).where(RunRecordRow.agent_id == agent_id)


def _count_orphan_stmt(model: Any, agent_column: Any):
    """数一张表的孤儿行；判据与 `_purge_orphan_stmt` 同一个函数，测试可直接对 sqlite 跑。"""
    return select(func.count()).select_from(model).where(
        _orphan_where(model, agent_column)
    )


def _purge_orphan_stmt(model: Any, agent_column: Any):
    """删一张表的孤儿行。"""
    return delete(model).where(_orphan_where(model, agent_column))


def _admin_event_where(
    *,
    types: Sequence[str] | None = None,
    severities: Sequence[int] | None = None,
    agent_id: int | None = None,
    trace_id: str | None = None,
    dedupe_key: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> ColumnElement[bool] | None:
    """后台检索的 where（一个维度都没给就是 `None` = 全表）。

    `find_events` 的 count 与数据页共用它；`agent_id` 走 `wake_queue` 子查询
    （「投递给该 agent 的事件」），不对 `event` 表做 join，避免一条事件多行。
    """
    conditions: list[ColumnElement[bool]] = []
    if types:
        conditions.append(Event.type.in_(list(types)))
    if severities:
        conditions.append(Event.severity.in_(list(severities)))
    if agent_id is not None:
        conditions.append(
            Event.id.in_(select(WakeQueue.event_id).where(WakeQueue.agent_id == agent_id))
        )
    if trace_id:
        conditions.append(Event.trace_id == trace_id)
    if dedupe_key:
        conditions.append(Event.dedupe_key == dedupe_key)
    if since:
        conditions.append(Event.created_at >= since)
    if until:
        conditions.append(Event.created_at <= until)
    if not conditions:
        return None
    return and_(*conditions)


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

    async def find_events(
        self,
        *,
        types: Sequence[str] | None = None,
        severities: Sequence[int] | None = None,
        agent_id: int | None = None,
        trace_id: str | None = None,
        dedupe_key: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[int, list[EventRecord]]:
        # 一条 where 同时用于 count 与数据页：两份各自拼是 total 与翻页对不上的经典来源
        where = _admin_event_where(
            types=types,
            severities=severities,
            agent_id=agent_id,
            trace_id=trace_id,
            dedupe_key=dedupe_key,
            since=since,
            until=until,
        )
        count_stmt = select(func.count()).select_from(Event)
        if where is not None:
            count_stmt = count_stmt.where(where)
        total = int((await self.session.execute(count_stmt)).scalar_one())

        stmt = select(Event)
        if where is not None:
            stmt = stmt.where(where)
        stmt = stmt.order_by(Event.created_at.desc(), Event.id.desc()).limit(limit).offset(offset)
        rows = (await self.session.execute(stmt)).scalars()
        return total, [_event(r) for r in rows]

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

    async def get_wake(self, wake_id: int) -> WakeItem | None:
        row = await self.session.get(WakeQueue, wake_id)
        return _wake(row) if row is not None else None

    async def list_wakes_for_event(self, event_id: int) -> list[WakeItem]:
        stmt = (
            select(WakeQueue)
            .where(WakeQueue.event_id == event_id)
            .order_by(WakeQueue.priority, WakeQueue.id)
        )
        rows = (await self.session.execute(stmt)).scalars()
        return [_wake(r) for r in rows]

    async def list_wakes_for_events(self, event_ids: Sequence[int]) -> list[WakeItem]:
        if not event_ids:
            return []
        stmt = select(WakeQueue).where(WakeQueue.event_id.in_(list(event_ids)))
        rows = (await self.session.execute(stmt)).scalars()
        return [_wake(r) for r in rows]

    async def list_dead_letters(
        self, *, limit: int = 50, offset: int = 0
    ) -> tuple[int, list[tuple[WakeItem, EventRecord]]]:
        dead = WakeQueue.status == "dead"
        total = int(
            (
                await self.session.execute(
                    select(func.count()).select_from(WakeQueue).where(dead)
                )
            ).scalar_one()
        )
        stmt = (
            select(WakeQueue, Event)
            .join(Event, Event.id == WakeQueue.event_id)
            .where(dead)
            # 死得越多越靠前：attempts 是同一条死信的唯一「严重程度」信号
            .order_by(WakeQueue.attempts.desc(), WakeQueue.id.desc())
            .limit(limit)
            .offset(offset)
        )
        rows = (await self.session.execute(stmt)).all()
        return total, [(_wake(wake), _event(event)) for wake, event in rows]

    async def purge_agent_wakes(self, agent_id: int) -> int:
        """删该 agent 的全部唤醒项；与 `DeleteAgent` 同一个事务，失败一起回滚。"""
        result = await self.session.execute(_purge_agent_wakes_stmt(agent_id))
        return int(result.rowcount or 0)

    async def purge_agent_policy(self, agent_id: int) -> int:
        """删该 agent 的订阅声明；与 `DeleteAgent` 同一个事务。"""
        result = await self.session.execute(_purge_agent_policy_stmt(agent_id))
        return int(result.rowcount or 0)

    async def purge_agent_runs(self, agent_id: int) -> int:
        """删该 agent 的运行账；与 `DeleteAgent` 同一个事务。"""
        result = await self.session.execute(_purge_agent_runs_stmt(agent_id))
        return int(result.rowcount or 0)

    async def inspect_orphan_wakes(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for name, model, agent_column in _ORPHAN_TABLES:
            stmt = _count_orphan_stmt(model, agent_column)
            counts[name] = int((await self.session.execute(stmt)).scalar_one())
        counts["total"] = sum(counts.values())
        return counts

    async def purge_orphan_wakes(self) -> dict[str, int]:
        purged: dict[str, int] = {}
        for name, model, agent_column in _ORPHAN_TABLES:
            result = await self.session.execute(_purge_orphan_stmt(model, agent_column))
            purged[name] = int(result.rowcount or 0)
        purged["total"] = sum(purged.values())
        return purged

    # ------------------------------------------------------------------ 审计

    async def add_audit(self, record: AuditRecord) -> None:
        """后台写操作（重放 / 死信 / 手动发事件）的审计落库，随调用方事务提交。"""
        await audit_record(self.session, record)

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
