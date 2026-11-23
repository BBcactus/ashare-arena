"""唤醒排程用例：`wake.schedule` / `event.create` / 议程到点派发。

agent 的「排」只有两条合法路径，都落在事件中枢上：
- `wake.schedule` → 一条 agenda（到点由 `AgendaDispatcher` 转 `agent.agenda_due` 事件）；
- `event.create` → 只能造 `agent.self_trigger`，且**每天 3 条**（`security.md` §四防自激）。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, time

from app.agent.application.workspace import AddAgenda
from app.agent.domain.models import AgendaKind, AgendaStatus
from app.agent.domain.ports import AgentRepositoryPort
from app.shared.events.domain.models import NewEvent
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.errors import RateLimited
from app.shared.kernel.time import CN_TZ, now_utc, to_beijing_iso

# 自激防护：agent 每天最多自建 3 条触发事件（`security.md` §四）
MAX_SELF_TRIGGERS_PER_DAY = 3
SELF_TRIGGER_TYPE = "agent.self_trigger"


def _day_start(moment: datetime) -> datetime:
    local = moment.astimezone(CN_TZ)
    return datetime.combine(local.date(), time.min, tzinfo=CN_TZ)


@dataclass(slots=True)
class ScheduleWake:
    """`wake.schedule`：排一次未来的唤醒（落议程，到点由派发器投事件）。"""

    agents: AgentRepositoryPort

    async def execute(
        self,
        *,
        agent_id: int,
        due_at: datetime,
        reason: str,
        kind: AgendaKind | str = AgendaKind.PLAN,
        priority: int = 2,
        now: datetime | None = None,
    ) -> dict:
        fact = await AddAgenda(self.agents).execute(
            agent_id=agent_id,
            kind=kind,
            question=reason,
            due_at=due_at,
            priority=priority,
            created_by=f"agent:{agent_id}",
            now=now,
        )
        return fact | {"scheduled": True, "note": "到点由调度器投递 agent.agenda_due 事件"}


@dataclass(slots=True)
class CreateSelfTrigger:
    """`event.create`：agent 自建触发事件（每天 3 条上限）。"""

    events: EventStorePort

    async def execute(
        self,
        *,
        agent_id: int,
        subject_type: str,
        subject_id: str,
        payload: dict,
        reason: str = "",
        now: datetime | None = None,
    ) -> dict:
        now = now or now_utc()
        since = _day_start(now)
        used = await self.events.count_events(
            types=[SELF_TRIGGER_TYPE], origin=f"agent:{agent_id}", since=since
        )
        if used >= MAX_SELF_TRIGGERS_PER_DAY:
            raise RateLimited(
                f"自建触发事件每天限 {MAX_SELF_TRIGGERS_PER_DAY} 条（防自激）",
                detail={"used": used, "limit": MAX_SELF_TRIGGERS_PER_DAY},
            )
        from app.shared.events.application.publish import PublishEvent

        receipt = await PublishEvent(self.events).execute(
            NewEvent(
                type=SELF_TRIGGER_TYPE,
                subject_type=subject_type,
                subject_id=subject_id,
                payload=dict(payload) | {"reason": reason},
                dedupe_key=f"{SELF_TRIGGER_TYPE}:{agent_id}:{uuid.uuid4().hex}",
                origin=f"agent:{agent_id}",
                severity=2,
                as_of=now,
            ),
            now=now,
        )
        return {
            "event_id": receipt.event.id,
            "type": receipt.event.type,
            "remaining_today": MAX_SELF_TRIGGERS_PER_DAY - used - 1,
            "woken_agents": receipt.woken_agents,
        }


@dataclass(slots=True)
class AgendaDispatcher:
    """议程到点派发：pending → due + 投 `agent.agenda_due`（幂等靠 dedupe_key）。"""

    agents: AgentRepositoryPort
    events: EventStorePort

    async def execute(self, *, now: datetime | None = None, limit: int = 100) -> int:
        from app.shared.events.application.publish import PublishEvent

        now = now or now_utc()
        due = await self.agents.due_agenda(now)
        dispatched = 0
        publisher = PublishEvent(self.events)
        for item in due[:limit]:
            await publisher.execute(
                NewEvent(
                    type="agent.agenda_due",
                    subject_type="agenda",
                    subject_id=str(item.id),
                    payload={
                        "agenda_id": item.id,
                        "agent_id": item.agent_id,
                        "kind": item.kind.value,
                        "question": item.question,
                        "due_at": to_beijing_iso(item.due_at),
                    },
                    dedupe_key=f"agenda_due:{item.id}",
                    origin="scheduler",
                    severity=1,
                    as_of=now,
                ),
                now=now,
            )
            await self.agents.update_agenda(item.id, status=AgendaStatus.DUE)
            dispatched += 1
        if dispatched:
            await self.agents.commit()
        return dispatched


@dataclass(slots=True)
class ExpirePlans:
    """过期计划：到期自动置 expired（agent 忘了收口也不会一直挂着）。"""

    agents: AgentRepositoryPort

    async def execute(self, *, now: datetime | None = None) -> int:
        now = now or now_utc()
        count = await self.agents.expire_plans(now)
        if count:
            await self.agents.commit()
        return count


__all__ = [
    "MAX_SELF_TRIGGERS_PER_DAY",
    "AgendaDispatcher",
    "CreateSelfTrigger",
    "ExpirePlans",
    "ScheduleWake",
]
