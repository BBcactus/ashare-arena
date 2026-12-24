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
from datetime import datetime, time, timedelta
from uuid import UUID

from app.agent.application.workspace import AddAgenda
from app.agent.domain.agenda_origin import (
    agent_origin,
    is_owner_origin,
    is_wake_muted,
    schedule_origin,
    scheduled_event_type,
)
from app.agent.domain.commitment import (
    Cadence,
    Commitment,
    next_occurrence_at,
)
from app.agent.domain.commitment_tools import authorized_read_only_tools
from app.agent.domain.models import AgendaItem, AgendaKind, AgendaStatus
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
from app.shared.kernel.time import CN_TZ, now_utc, to_beijing_iso, to_cn

logger = logging.getLogger(__name__)

# 自激防护：agent 每天最多自建 3 条触发事件（`security.md` §四）。
# 常量放 catalog 是因为发布层（`shared/events/application/publish.py`）也要用——
# shared 不能反向 import agent 域。

#: 逾期议程再提醒的默认节流参数（可由 settings 覆盖后传入 execute）。
DEFAULT_OVERDUE_GRACE_SECONDS = 1800.0
DEFAULT_OVERDUE_INTERVAL_SECONDS = 3600.0
DEFAULT_OVERDUE_MAX_REMINDERS = 2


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


def agenda_due_payload(
    item: AgendaItem, commitment: Commitment | None
) -> dict:
    """议程到点 / 逾期提醒共用的事件 payload，字段与 listener 提示词口径一致。"""
    payload: dict = {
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
    if commitment is not None:
        # 任务到时**明确携带**本次实例与要求，靠 id 精确下发，不依赖会话记忆 / 相似度。
        payload |= {
            "commitment_id": commitment.commitment_id,
            "occurrence_at": to_beijing_iso(item.due_at),
            "deadline": to_beijing_iso(item.due_at + commitment.execution_window),
            "cadence": commitment.cadence.value,
            "required_tools": list(commitment.required_tools),
            "required_artifacts": list(commitment.required_artifacts),
        }
        if commitment.cadence_weekday is not None:
            payload["cadence_weekday"] = commitment.cadence_weekday
        if commitment.data_window is not None:
            payload["data_window"] = {
                "start": to_beijing_iso(commitment.data_window.start),
                "end": to_beijing_iso(commitment.data_window.end),
            }
    return payload


async def _tools_revoked_for(
    agents: AgentRepositoryPort, commitment: Commitment
) -> bool:
    """承诺要求的只读工具现在是否已撤权/未登记。"""
    if not commitment.required_tools:
        return False
    authorized = authorized_read_only_tools(
        await agents.list_readonly_tool_names(commitment.scope.agent_id)
    )
    return any(name not in authorized for name in commitment.required_tools)


async def _ensure_next_for(
    agents: AgentRepositoryPort,
    commitment: Commitment,
    current_due: datetime,
    now: datetime,
) -> None:
    """为每交易日 / 周度承诺补下一次；一次性承诺不补。"""
    if commitment.cadence not in (Cadence.EVERY_TRADING_DAY, Cadence.WEEKLY):
        return
    if commitment.canceled_at is not None or commitment.superseded_by:
        return
    next_at = next_occurrence_at(
        commitment, after=max(to_cn(now), to_cn(current_due))
    )
    if next_at is None:
        return
    await agents.ensure_commitment_agenda(
        agent_id=commitment.scope.agent_id,
        commitment_id=commitment.commitment_id,
        kind=AgendaKind.PLAN,
        question=commitment.title or commitment.commitment_id,
        due_at=next_at,
        priority=2,
        created_by=f"commitment:{commitment.commitment_id}",
    )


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
                await self.agents.update_agenda(
                    item.id, status=AgendaStatus.DONE, auto_closed_at=now
                )
                changed += 1
                continue
            commitment: Commitment | None = None
            if item.commitment_id:
                commitment = await self.agents.get_commitment(item.commitment_id)
                if commitment is None:
                    # 父记录被删（目前无接口会删，防御性）：不投一条无法核验的唤醒。
                    logger.warning("议程 %s 的承诺 %s 不存在", item.id, item.commitment_id)
                    await self.agents.update_agenda(
                        item.id, status=AgendaStatus.DONE, auto_closed_at=now
                    )
                    changed += 1
                    continue
                if commitment.canceled_at is not None or commitment.superseded_by:
                    # 取消 / 替代先于旧任务重试：在途的旧行只收尾，不投事件、不补下一次。
                    await self.agents.update_agenda(
                        item.id, status=AgendaStatus.DONE, auto_closed_at=now
                    )
                    changed += 1
                    continue
                if await self._tools_revoked(commitment):
                    # 建诺后 owner 撤了必需工具：这次不投旧授权，只收尾并保留后续节律
                    # （重新授权后下一次还能正常到点）。
                    await self.agents.update_agenda(
                        item.id, status=AgendaStatus.DONE, auto_closed_at=now
                    )
                    await self._ensure_next(commitment, item.due_at, now)
                    changed += 1
                    continue
                if to_cn(now) > to_cn(item.due_at) + commitment.execution_window:
                    # 长期离线 / 进程中断后补看：过期这一次不重放动作，只收尾并排下一次。
                    await self.agents.update_agenda(
                        item.id, status=AgendaStatus.DONE, auto_closed_at=now
                    )
                    await self._ensure_next(commitment, item.due_at, now)
                    changed += 1
                    continue
            payload = agenda_due_payload(item, commitment)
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
            # 同事务：投事件 + 回写 trigger_event_id + 补下一次，失败一起回滚。
            receipt = await publisher.execute(event, now=now, commit=False)
            await self.agents.mark_agenda_dispatched(
                item.id,
                trigger_event_id=receipt.event.id,
                dispatched_at=now,
            )
            if commitment is not None:
                await self._ensure_next(commitment, item.due_at, now)
            dispatched += 1
            changed += 1
        if changed:
            await self.agents.commit()
        return dispatched

    async def _tools_revoked(self, commitment: Commitment) -> bool:
        """承诺要求的只读工具现在是否已撤权/未登记。"""
        return await _tools_revoked_for(self.agents, commitment)

    async def _ensure_next(
        self, commitment: Commitment, current_due: datetime, now: datetime
    ) -> None:
        """为每交易日 / 周度承诺补下一次；一次性承诺不补。

        `after=max(now, current_due)`：迟到 / 停机后只补**下一次未来**，不重放历史，
        也不无限补行；唯一索引兜底并发重复。
        """
        await _ensure_next_for(self.agents, commitment, current_due, now)


@dataclass(slots=True)
class RemindOverdueAgenda:
    """逾期议程再提醒：已投出（`due`）但长时间没有 `agenda_done` 的议程按节流再唤醒。

    - 首次提醒要等宽限期 `grace_seconds` 过（给 agent 留出处理本次唤醒的时间）；
    - 两次提醒至少间隔 `interval_seconds`，最多提醒 `max_reminders` 次；
    - 每次提醒用独立 `dedupe_key`（`agenda_due:{id}:overdue:{seq}`），事件中枢幂等；
    - 复用 `agent.agenda_due` 事件与现有订阅 / 唤醒预算 / 静默策略，不新造旁路；
    - 关闭 (`agenda_done` / 取消 / 撤权) 后不再提醒；撤权收尾仍按承诺节律补下一次；
    - 绑定承诺过了执行窗（`due_at + execution_window`）即停普通提醒：该次判 missed/
      failed/unproven 由后台核验作业通知 owner（item 622），周期承诺照常补下一次。
    - 普通未绑定承诺的议程保持兼容（只受 grace/interval/max_reminders 约束）。
    """

    agents: AgentRepositoryPort
    events: EventStorePort

    async def execute(
        self,
        *,
        now: datetime | None = None,
        grace_seconds: float = DEFAULT_OVERDUE_GRACE_SECONDS,
        interval_seconds: float = DEFAULT_OVERDUE_INTERVAL_SECONDS,
        max_reminders: int = DEFAULT_OVERDUE_MAX_REMINDERS,
        limit: int = 100,
    ) -> int:
        from app.shared.events.application.publish import PublishEvent

        if grace_seconds < 0 or interval_seconds < 0 or max_reminders < 0 or limit < 0:
            raise InvalidArgument(
                "逾期提醒参数不能为负",
                detail={
                    "grace_seconds": grace_seconds,
                    "interval_seconds": interval_seconds,
                    "max_reminders": max_reminders,
                    "limit": limit,
                },
            )
        if max_reminders == 0 or limit == 0:
            return 0
        now = now or now_utc()
        items = await self.agents.overdue_agenda(
            due_before=now - timedelta(seconds=grace_seconds),
            last_reminded_before=now - timedelta(seconds=interval_seconds),
            max_reminders=max_reminders,
            limit=limit,
        )
        publisher = PublishEvent(self.events)
        reminded = 0
        changed = 0
        for item in items:
            if is_wake_muted(item.created_by):
                await self.agents.update_agenda(
                    item.id, status=AgendaStatus.DONE, auto_closed_at=now
                )
                changed += 1
                continue
            commitment: Commitment | None = None
            if item.commitment_id:
                commitment = await self.agents.get_commitment(item.commitment_id)
                if commitment is None:
                    logger.warning(
                        "逾期议程 %s 的承诺 %s 不存在", item.id, item.commitment_id
                    )
                    await self.agents.update_agenda(
                        item.id, status=AgendaStatus.DONE, auto_closed_at=now
                    )
                    changed += 1
                    continue
                if commitment.canceled_at is not None or commitment.superseded_by:
                    await self.agents.update_agenda(
                        item.id, status=AgendaStatus.DONE, auto_closed_at=now
                    )
                    changed += 1
                    continue
                if await _tools_revoked_for(self.agents, commitment):
                    await self.agents.update_agenda(
                        item.id, status=AgendaStatus.DONE, auto_closed_at=now
                    )
                    await _ensure_next_for(
                        self.agents, commitment, item.due_at, now
                    )
                    changed += 1
                    continue
                if to_cn(now) > to_cn(item.due_at) + commitment.execution_window:
                    # 绑定承诺已过执行窗（due_at + execution_window）：普通「逾期再提醒」
                    # 到此为止，不再无限/反复叫醒；未兑现的事实由后台核验作业
                    # （VerifyCommitments）判 missed/failed/unproven 并通知 owner。
                    # 收尾带 auto_closed_at：系统自动关闭不是 agent 的完成声明，
                    # 不能被当成 agenda_done 自述（否则普通承诺会误判 declared_done）。
                    # 周期承诺照常补下一次（_ensure_next_for 只对周度/每日生效）。
                    await self.agents.update_agenda(
                        item.id, status=AgendaStatus.DONE, auto_closed_at=now
                    )
                    await _ensure_next_for(
                        self.agents, commitment, item.due_at, now
                    )
                    changed += 1
                    continue
            seq = item.overdue_reminder_count + 1
            payload = agenda_due_payload(item, commitment) | {
                "overdue": True,
                "reminder_count": seq,
                "original_due_at": to_beijing_iso(item.due_at),
                "grace_seconds": grace_seconds,
            }
            event = NewEvent(
                type="agent.agenda_due",
                subject_type="agenda",
                subject_id=str(item.id),
                payload=payload,
                dedupe_key=f"agenda_due:{item.id}:overdue:{seq}",
                origin="scheduler",
                severity=1,
                as_of=now,
            )
            receipt = await publisher.execute(event, now=now, commit=False)
            if not receipt.created:
                continue
            changed += 1  # 事件已 append：即使计数乐观更新失败也必须提交，避免事件回滚
            recorded = await self.agents.record_overdue_reminder(
                item.id,
                expected_count=item.overdue_reminder_count,
                reminded_at=now,
            )
            if not recorded:
                logger.info(
                    "议程 %s 逾期提醒计数已被并发推进（expected=%s）",
                    item.id,
                    item.overdue_reminder_count,
                )
                continue
            reminded += 1
        if changed:
            await self.agents.commit()
        return reminded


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
    "RemindOverdueAgenda",
    "ScheduleWake",
]
