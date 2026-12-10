"""唤醒排程用例：`wake.schedule` / `event.create` / 议程到点派发。

agent 的「排」只有两条合法路径，都落在事件中枢上：
- `wake.schedule` → 一条 agenda（到点由 `AgendaDispatcher` 转事件：普通议程发
  `agent.agenda_due`，声明了 `event_type` 的盘后时点发那条 `schedule.*`）；
- `event.create` → 只能造 `agent.self_trigger`，且**每天 3 条**（`security.md` §四防自激）。

盘后调度（owner 2026-11-23：需不需要由 agent 自己决定）：系统不给所有 agent 排固定
盘后任务，只负责「到点了把 agent 自己声明的那条 `schedule.*` 发出来」，并且只投给声明者。
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, time
from uuid import UUID

from app.agent.application.workspace import AddAgenda
from app.agent.domain.agenda_origin import (
    agent_origin,
    is_owner_origin,
    is_wake_muted,
    schedule_origin,
    scheduled_event_type,
)
from app.agent.domain.models import AgendaKind, AgendaStatus
from app.agent.domain.ports import AgentRepositoryPort
from app.shared.events.domain.catalog import (
    MAX_SELF_TRIGGERS_PER_DAY,
    SCHEDULE_TYPES,
    SELF_TRIGGER_TYPE,
    self_trigger_quota_key,
    severity_of,
)
from app.shared.events.domain.models import NewEvent
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.errors import InvalidArgument, RateLimited
from app.shared.kernel.time import CN_TZ, now_utc, to_beijing_iso

logger = logging.getLogger(__name__)

# 自激防护：agent 每天最多自建 3 条触发事件（`security.md` §四）。
# 常量放 catalog 是因为发布层（`shared/events/application/publish.py`）也要用——
# shared 不能反向 import agent 域。


def _day_start(moment: datetime) -> datetime:
    local = moment.astimezone(CN_TZ)
    return datetime.combine(local.date(), time.min, tzinfo=CN_TZ)


def schedule_dedupe_key(event_type: str, agent_id: UUID, due_at: datetime) -> str:
    """盘后时点的幂等键：**同一天同一时点（分钟粒度）只发一次**。

    不带 agenda_id 是刻意的：agent 重复声明同一时点、或服务重启后重新声明，都应该
    命中同一个键（`event.dedupe_key` 唯一），不会把同一条盘后事件发两遍。日期按上海
    时区取，跨日边界跟采集口径一致。
    """
    local = due_at.astimezone(CN_TZ)
    return f"{event_type}:{agent_id}:{local:%Y%m%dT%H%M}"


@dataclass(slots=True)
class ScheduleWake:
    """`wake.schedule`：排一次未来的唤醒（落议程，到点由派发器投事件）。

    `event_type` 可选：不传 = 普通议程（到点发 `agent.agenda_due`，行为不变）；传了就
    必须是 catalog 里的 `schedule.*`（`schedule.open/pre_plan/auction/close/reflect/research`），
    到点发这条事件、只唤醒声明它的 agent —— 这就是「盘后调度由 agent 自己决定」的入口。
    """

    agents: AgentRepositoryPort

    async def execute(
        self,
        *,
        agent_id: UUID,
        due_at: datetime,
        reason: str,
        kind: AgendaKind | str = AgendaKind.PLAN,
        priority: int = 2,
        event_type: str | None = None,
        now: datetime | None = None,
    ) -> dict:
        event_type = (event_type or "").strip() or None
        if event_type is not None and event_type not in SCHEDULE_TYPES:
            raise InvalidArgument(
                "盘后调度只能用 catalog 里已注册的 schedule.* 事件",
                detail={"event_type": event_type, "allowed": sorted(SCHEDULE_TYPES)},
            )
        fact = await AddAgenda(self.agents).execute(
            agent_id=agent_id,
            kind=kind,
            question=reason,
            due_at=due_at,
            priority=priority,
            created_by=(
                schedule_origin(agent_id, event_type)
                if event_type is not None
                else agent_origin(agent_id)
            ),
            now=now,
        )
        note = (
            f"到点由调度器投递 {event_type} 事件（只投给本 agent，需订阅该事件）"
            if event_type is not None
            else "到点由调度器投递 agent.agenda_due 事件"
        )
        return fact | {
            "scheduled": True,
            "event_type": event_type,
            "note": note,
        }


@dataclass(slots=True)
class CreateSelfTrigger:
    """`event.create`：agent 自建触发事件（每天 3 条上限）。"""

    events: EventStorePort

    async def execute(
        self,
        *,
        agent_id: UUID,
        subject_type: str,
        subject_id: str,
        payload: dict,
        reason: str = "",
        now: datetime | None = None,
    ) -> dict:
        now = now or now_utc()
        since = _day_start(now)
        origin = f"agent:{agent_id}"
        # 专用端点的预检也拿同一把锁（item 92 P2-1）：并发的第 4 个请求在这里就拿到
        # 真实 used（而不是都读到 0 再被发布层逐个拒绝），`remaining_today` 才准。
        await self.events.lock_publish_quota(
            key=self_trigger_quota_key(origin, since.date().isoformat())
        )
        used = await self.events.count_events(
            types=[SELF_TRIGGER_TYPE], origin=origin, since=since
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
                origin=origin,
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
    """议程到点派发：pending → due + 投事件（幂等靠 dedupe_key）。

    两种议程走两条事件路径，其余行为一致（同一个事务、置 DUE、有派发才 commit）：
    - 普通议程（`created_by` 无 `;schedule=`）→ `agent.agenda_due`，dedupe 用 agenda_id，
      一条议程一辈子只派发一次；
    - 盘后时点（`created_by` 带 `;schedule=schedule.xxx`）→ 发 agent 自己声明的
      `schedule.*`，payload 带 `target_agent_id` 定向，dedupe 用「类型 + agent + 当天该分钟」，
      所以重启后重新声明同一时点也不会把当天那条再发一遍。
    """

    agents: AgentRepositoryPort
    events: EventStorePort

    async def execute(self, *, now: datetime | None = None, limit: int = 100) -> int:
        from app.shared.events.application.publish import PublishEvent

        now = now or now_utc()
        due = await self.agents.due_agenda(now)
        dispatched = 0
        changed = 0
        publisher = PublishEvent(self.events)
        for item in due[:limit]:
            if is_wake_muted(item.created_by):
                # owner 留的事但关了唤醒（`;nowake`）：到点只把这条议程收掉，不投事件。
                # 留着 pending 会让它永远挂在未结议程里、还每 30 秒被扫一次。
                await self.agents.update_agenda(item.id, status=AgendaStatus.DONE)
                changed += 1
                continue
            payload = {
                "agenda_id": item.id,
                "agent_id": item.agent_id,
                "kind": item.kind.value,
                "question": item.question,
                "due_at": to_beijing_iso(item.due_at),
                "created_by": item.created_by,
                "from_owner": is_owner_origin(item.created_by),
            }
            if item.body:
                # owner 写的正文整段交给 agent：listener 把 payload 直接铺进提示词
                payload["body"] = item.body
            event_type = scheduled_event_type(item.created_by)
            if event_type is not None and event_type not in SCHEDULE_TYPES:
                # 声明时校验过，这里不认只可能是 catalog 后来改了：降级成普通议程，
                # 别让 agent 因为一条调度声明彻底收不到唤醒。
                logger.warning(
                    "议程 %s 声明的盘后事件 %s 未注册，按普通议程派发",
                    item.id,
                    event_type,
                )
                event_type = None
            if event_type is None:
                event = NewEvent(
                    type="agent.agenda_due",
                    subject_type="agenda",
                    subject_id=str(item.id),
                    payload=payload,
                    dedupe_key=f"agenda_due:{item.id}",
                    origin="scheduler",
                    severity=1,
                    as_of=now,
                )
            else:
                event = NewEvent(
                    type=event_type,
                    subject_type="agent",
                    subject_id=str(item.agent_id),
                    payload=payload | {"target_agent_id": item.agent_id},
                    dedupe_key=schedule_dedupe_key(event_type, item.agent_id, item.due_at),
                    origin="scheduler",
                    severity=severity_of(event_type),
                    as_of=now,
                )
            await publisher.execute(event, now=now)
            await self.agents.update_agenda(item.id, status=AgendaStatus.DUE)
            dispatched += 1
            changed += 1
        if changed:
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
