"""日历聚合仓储（adapter）：四张表一次查齐，再交给 application 按天分桶。

**不是** N+1：一天一查在 20 agent × 一个月下会变成 600 次往返。这里每个来源一条
SQL（4 条），区间过滤走各自的 `(agent_id, 时间)` 索引。

`run_record` 在 `shared/events` 域，但它是共享内核（shared），agent 基础设施读它不算
跨域越界——和 `admin_agent_repository.py` 读 identity 的 Agent 表同一个先例。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.calendar import CalendarEntry, CalendarEntryKind
from app.agent.infrastructure.models import AgendaItem, Note, Plan
from app.identity.infrastructure.models import Agent as AgentRow
from app.shared.events.infrastructure.models import RunRecord

#: 自己给自己排的时间点（`wake.py` 调 `AddAgenda` 时写 `created_by=f"agent:{id}"`）。
SELF_WAKE_PREFIX = "agent:"
#: 人直接下的指令（listener / 对话页），这种唤醒一定是值得上日历的事。
HUMAN_ORIGIN_PREFIX = "human"

_WAKE_TITLES: dict[str, str] = {
    "running": "唤醒进行中",
    "failed": "唤醒失败",
    "timeout": "唤醒超时",
}


def _wake_title(state: str, outcome: str | None, origin: str) -> str:
    """一次唤醒的标题：人指令 > 异常态 > 有产出 > 兜底。"""
    if origin.lower().startswith(HUMAN_ORIGIN_PREFIX):
        return "人指令唤醒"
    if state in _WAKE_TITLES:
        return _WAKE_TITLES[state]
    if outcome == "acted":
        return "唤醒后动手"
    return "唤醒"


class SqlCalendarRepository:
    """`CalendarRepositoryPort` 的实现。只读，不 commit。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def collect_entries(
        self, *, agent_ids: list[int], start: datetime, end: datetime
    ) -> list[CalendarEntry]:
        if not agent_ids:
            return []
        names = await self._agent_names(agent_ids)
        entries = [
            *await self._notes(agent_ids, start, end, names),
            *await self._agenda(agent_ids, start, end, names),
            *await self._plans(agent_ids, start, end, names),
            *await self._wakes(agent_ids, start, end, names),
        ]
        entries.sort(key=lambda item: item.at)
        return entries

    async def _agent_names(self, agent_ids: list[int]) -> dict[int, str]:
        rows = (
            await self.session.execute(
                select(AgentRow.id, AgentRow.name).where(AgentRow.id.in_(agent_ids))
            )
        ).all()
        return {int(row.id): str(row.name) for row in rows}

    async def _notes(
        self, agent_ids: list[int], start: datetime, end: datetime, names: dict[int, str]
    ) -> list[CalendarEntry]:
        rows = (
            await self.session.execute(
                select(Note.id, Note.agent_id, Note.subject, Note.created_at).where(
                    Note.agent_id.in_(agent_ids),
                    Note.created_at >= start,
                    Note.created_at < end,
                )
            )
        ).all()
        return [
            CalendarEntry(
                kind=CalendarEntryKind.NOTE,
                entry_id=f"note:{row.id}",
                agent_id=int(row.agent_id),
                agent_name=names.get(int(row.agent_id), ""),
                title=str(row.subject),
                at=row.created_at,
                status=None,
                source="note",
            )
            for row in rows
        ]

    async def _agenda(
        self, agent_ids: list[int], start: datetime, end: datetime, names: dict[int, str]
    ) -> list[CalendarEntry]:
        rows = (
            await self.session.execute(
                select(
                    AgendaItem.id,
                    AgendaItem.agent_id,
                    AgendaItem.question,
                    AgendaItem.due_at,
                    AgendaItem.status,
                    AgendaItem.created_by,
                ).where(
                    AgendaItem.agent_id.in_(agent_ids),
                    AgendaItem.due_at >= start,
                    AgendaItem.due_at < end,
                )
            )
        ).all()
        return [
            CalendarEntry(
                kind=CalendarEntryKind.WAKE
                if str(row.created_by).startswith(SELF_WAKE_PREFIX)
                else CalendarEntryKind.AGENDA,
                entry_id=f"agenda:{row.id}",
                agent_id=int(row.agent_id),
                agent_name=names.get(int(row.agent_id), ""),
                title=str(row.question),
                at=row.due_at,
                status=str(row.status),
                source="agenda_item",
            )
            for row in rows
        ]

    async def _plans(
        self, agent_ids: list[int], start: datetime, end: datetime, names: dict[int, str]
    ) -> list[CalendarEntry]:
        rows = (
            await self.session.execute(
                select(
                    Plan.plan_id, Plan.agent_id, Plan.thesis, Plan.status, Plan.created_at
                ).where(
                    Plan.agent_id.in_(agent_ids),
                    Plan.created_at >= start,
                    Plan.created_at < end,
                )
            )
        ).all()
        return [
            CalendarEntry(
                kind=CalendarEntryKind.PLAN,
                entry_id=f"plan:{row.plan_id}",
                agent_id=int(row.agent_id),
                agent_name=names.get(int(row.agent_id), ""),
                title=str(row.thesis),
                at=row.created_at,
                status=str(row.status),
                source="plan",
            )
            for row in rows
        ]

    async def _wakes(
        self, agent_ids: list[int], start: datetime, end: datetime, names: dict[int, str]
    ) -> list[CalendarEntry]:
        """只取值得上日历的唤醒：有产出 / 异常态 / 人指令，纯 noop 是噪声。"""
        rows = (
            await self.session.execute(
                select(
                    RunRecord.id,
                    RunRecord.agent_id,
                    RunRecord.state,
                    RunRecord.outcome,
                    RunRecord.origin,
                    RunRecord.started_at,
                ).where(
                    RunRecord.agent_id.in_(agent_ids),
                    RunRecord.started_at >= start,
                    RunRecord.started_at < end,
                    or_(
                        RunRecord.state != "ok",
                        RunRecord.outcome == "acted",
                        RunRecord.origin.like(f"{HUMAN_ORIGIN_PREFIX}%"),
                    ),
                )
            )
        ).all()
        return [
            CalendarEntry(
                kind=CalendarEntryKind.WAKE,
                entry_id=f"run:{row.id}",
                agent_id=int(row.agent_id),
                agent_name=names.get(int(row.agent_id), ""),
                title=_wake_title(str(row.state), row.outcome, str(row.origin)),
                at=row.started_at,
                status=str(row.outcome or row.state),
                source="run_record",
            )
            for row in rows
        ]
