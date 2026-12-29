"""事件 / 行动两个只读视图的 PostgreSQL 实现（`docs/my-agent.md` §3）。

三件事在这里定死：

1. **真分页**：`count(*)` 与数据页用同一套 where，前端拿到的 `total` 不是窗口内的假总数；
2. **归属不在这里判断**：调用方（api 层）先用 `GetMyAgent` 确认这个 agent 属于当前用户，
   这里只按 `agent_id` 取数，不接收任何客户端可伪造的 id；
3. **不伪造**：某轮没有任何产出就是空 `outputs`，没有唤醒源事件就 `trigger=None`，
   不补一条「未知执行」。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.feed import ActionEntry, AgentActionPort, AgentEventPort, SkipEntry
from app.agent.infrastructure.models import AgendaItem as AgendaRow
from app.agent.infrastructure.models import Note as NoteRow
from app.agent.infrastructure.models import Plan as PlanRow
from app.shared.events.domain.models import EventRecord, RunRecord
from app.shared.events.domain.render import first_sentence
from app.shared.events.infrastructure.models import Event, SubscriptionSkip, WakeQueue
from app.shared.events.infrastructure.models import RunRecord as RunRecordRow
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.kernel.time import now_utc

#: 产出标题里正文的截断长度（列表一行放得下）
OUTPUT_TITLE_CHARS = 40


def _wake_id(session_id: str) -> int | None:
    """`run_record.session_id` 形如 `wake:123`。"""
    prefix, _, raw = (session_id or "").partition(":")
    if prefix != "wake" or not raw.isdigit():
        return None
    return int(raw)


def _event_scope(agent_id: UUID):
    """「该 agent 的事件」= 关于它的 ∪ 经唤醒队列投递给它的（与 history 同口径）。"""
    wake_event_ids = select(WakeQueue.event_id).where(WakeQueue.agent_id == agent_id)
    return or_(
        and_(Event.subject_type == "agent", Event.subject_id == str(agent_id)),
        Event.id.in_(wake_event_ids),
    )


class SqlAgentEventRepository(AgentEventPort):
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def page_events(
        self,
        agent_id: UUID,
        *,
        offset: int,
        limit: int,
        type_prefixes: Sequence[str] | None = None,
        exclude_prefixes: Sequence[str] | None = None,
    ) -> tuple[list[EventRecord], int]:
        where = _event_scope(agent_id)
        if type_prefixes:
            where = and_(
                where,
                or_(*(Event.type.like(f"{prefix}%") for prefix in type_prefixes)),
            )
        if exclude_prefixes:
            where = and_(
                where,
                *(
                    ~Event.type.like(f"{prefix}%")
                    for prefix in exclude_prefixes
                ),
            )
        total = int(
            (
                await self.session.execute(
                    select(func.count()).select_from(Event).where(where)
                )
            ).scalar_one()
            or 0
        )
        rows = (
            await self.session.execute(
                select(Event.id)
                .where(where)
                .order_by(Event.as_of.desc(), Event.id.desc())
                .offset(offset)
                .limit(limit)
            )
        ).scalars()
        ids = list(rows)
        if not ids:
            return [], total
        # 复用事件中枢的映射：事件对外只有一种 payload 形态，不在读取侧再拼一份
        events = {event.id: event for event in await SqlEventStore(self.session).list_events_by_ids(ids)}
        return [events[i] for i in ids if i in events], total


def _title(kind: str, value: str) -> str:
    text = " ".join((value or "").split())
    if len(text) > OUTPUT_TITLE_CHARS:
        text = text[:OUTPUT_TITLE_CHARS] + "…"
    return f"{kind} · {text}" if text else kind


class SqlAgentActionRepository(AgentActionPort):
    """运行账 + 这一轮里落库的产出（note / plan / agenda）。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def page_skips(
        self,
        agent_id: UUID,
        *,
        limit: int,
        event_type: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[SkipEntry]:
        """发布时被闸门拦下、没进唤醒队列的事件（`subscription_skip` 是唯一落表的原因）。

        时间窗按 `event.created_at`（跳过发生的时刻）过滤：`subscription_skip` 自己没有
        时间列，拿 `as_of` 会答错「几点被拦下」（`as_of` 是事件的事实时点，可能早于发布）。
        """
        clauses = [SubscriptionSkip.agent_id == agent_id]
        if event_type:
            # `域.*` 与 `subscribe_list` 的写法一致；精确类型走等值，避免 `market.*` 误匹配
            if event_type.endswith(".*"):
                clauses.append(Event.type.like(f"{event_type[:-1]}%"))
            else:
                clauses.append(Event.type == event_type)
        if since is not None:
            clauses.append(Event.created_at >= since)
        if until is not None:
            clauses.append(Event.created_at <= until)
        rows = (
            await self.session.execute(
                select(SubscriptionSkip.event_id, SubscriptionSkip.reason)
                .join(Event, Event.id == SubscriptionSkip.event_id)
                .where(and_(*clauses))
                .order_by(Event.created_at.desc(), SubscriptionSkip.event_id.desc())
                .limit(limit)
            )
        ).all()
        if not rows:
            return []
        records = {
            record.id: record
            for record in await SqlEventStore(self.session).list_events_by_ids(
                [event_id for event_id, _ in rows]
            )
        }
        return [
            SkipEntry(event=records[event_id], reason=reason)
            for event_id, reason in rows
            if event_id in records
        ]

    async def page_actions(
        self, agent_id: UUID, *, offset: int, limit: int
    ) -> tuple[list[ActionEntry], int]:
        total = int(
            (
                await self.session.execute(
                    select(func.count()).select_from(RunRecordRow).where(
                        RunRecordRow.agent_id == agent_id
                    )
                )
            ).scalar_one()
            or 0
        )
        page_ids = list(
            (
                await self.session.execute(
                    select(RunRecordRow.id)
                    .where(RunRecordRow.agent_id == agent_id)
                    .order_by(RunRecordRow.started_at.desc(), RunRecordRow.id.desc())
                    .offset(offset)
                    .limit(limit)
                )
            ).scalars()
        )
        if not page_ids:
            return [], total

        store = SqlEventStore(self.session)
        runs = {run.id: run for run in await store.list_runs_by_ids(page_ids)}
        ordered = [runs[i] for i in page_ids if i in runs]
        triggers = await self._triggers(ordered)
        buckets = self._buckets(ordered)
        outputs = await self._outputs(
            agent_id,
            start=min(run.started_at for run in ordered),
            end=now_utc(),
        )
        for output in outputs:
            for run in buckets:
                if run["lower"] <= output["at"] <= run["upper"]:
                    run["outputs"].append(output)
                    break

        by_run = {run["run"].id: run["outputs"] for run in buckets}
        return [
            ActionEntry(
                run=run,
                trigger=triggers.get(run.id),
                outputs=tuple(by_run.get(run.id, ())),
            )
            for run in ordered
        ], total

    async def _triggers(self, runs: list[RunRecord]) -> dict[int, EventRecord]:
        """运行 → 唤醒 → 源事件：补齐「为什么被叫醒」。"""
        wake_by_run: dict[int, int] = {}
        for run in runs:
            wake = _wake_id(run.session_id)
            if wake is not None:
                wake_by_run[run.id] = wake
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
        events = {
            event.id: event
            for event in await SqlEventStore(self.session).list_events_by_ids(
                [event_id for event_id in event_by_wake.values() if event_id]
            )
        }
        return {
            run_id: events[event_by_wake[wake_id]]
            for run_id, wake_id in wake_by_run.items()
            if event_by_wake.get(wake_id) in events
        }

    def _buckets(self, ordered: list[RunRecord]) -> list[dict]:
        """给每轮算时间窗：收尾了取到 `ended_at`，没收尾取到下一轮开始。

        没跑完的最后一轮取到 `now`，否则它的产出会无处可挂。
        """
        ascending = sorted(ordered, key=lambda run: (run.started_at, run.id))
        now = now_utc()
        buckets: list[dict] = []
        for index, run in enumerate(ascending):
            next_start = ascending[index + 1].started_at if index + 1 < len(ascending) else None
            upper = run.ended_at or next_start or now
            if next_start is not None and upper > next_start:
                upper = next_start
            buckets.append({"run": run, "lower": run.started_at, "upper": upper, "outputs": []})
        return buckets

    async def _outputs(
        self, agent_id: UUID, *, start: datetime, end: datetime
    ) -> list[dict]:
        """窗口内的记忆产出：笔记 / 计划 / 议程（它们才是「这一轮做了什么判断」）。"""
        items: list[dict] = []

        notes = (
            await self.session.execute(
                select(NoteRow.id, NoteRow.subject, NoteRow.claim, NoteRow.created_at).where(
                    NoteRow.agent_id == agent_id,
                    NoteRow.created_at >= start,
                    NoteRow.created_at <= end,
                )
            )
        ).all()
        items.extend(
            {
                "kind": "note",
                "id": row.id,
                # 判断在 claim 里（subject 只是标题）：列表要能直接读出结论，用首句
                "title": _title("笔记", first_sentence(row.claim or row.subject)),
                "at": row.created_at,
            }
            for row in notes
        )

        plans = (
            await self.session.execute(
                select(PlanRow.plan_id, PlanRow.thesis, PlanRow.created_at).where(
                    PlanRow.agent_id == agent_id,
                    PlanRow.created_at >= start,
                    PlanRow.created_at <= end,
                )
            )
        ).all()
        items.extend(
            {
                "kind": "plan",
                "id": row.plan_id,
                "title": _title("计划", row.thesis),
                "at": row.created_at,
            }
            for row in plans
        )

        agenda = (
            await self.session.execute(
                select(AgendaRow.id, AgendaRow.question, AgendaRow.created_at).where(
                    AgendaRow.agent_id == agent_id,
                    AgendaRow.created_at >= start,
                    AgendaRow.created_at <= end,
                )
            )
        ).all()
        items.extend(
            {
                "kind": "agenda",
                "id": row.id,
                "title": _title("议程", row.question),
                "at": row.created_at,
            }
            for row in agenda
        )
        return sorted(items, key=lambda item: item["at"])
