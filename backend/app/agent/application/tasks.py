"""agent 任务板用例（item 111 / S5，`docs/proposal-agent-collaboration.md` §2.4）。

三个设计判断：

1. **地址 + 回执**：派发落 `agent_task` 行（地址 = `to_agent_id`），状态机推进就是
   回执；同时投一条**定向 P2** `agent.task_assigned`（`payload.agent_id` 让发布层
   收敛到目标 agent，不会广播）。回执事件 `agent.task_status` 投回发起方，但**不默认
   订阅**——A 下次唤醒读 `task_list` 就能看到 `declined`，不需要为每条回执再唤醒一次。
2. **depth 在写入时算死**：子任务必须带 `parent_task_id`，且父任务必须是**自己收到的**
   任务；`depth = parent.depth + 1`，> 上限直接拒（`task.depth_exceeded`）。这挡住
   A→B→A→B 的无限接力，也挡住 B 拿别人的任务当父任务来「借深度」。
3. **权限不随任务走**：这里只写任务与事件，不碰 `run_record.access`，也不改目标
   agent 的 mandate / autoexec。任务通知的 origin 是 `agent:{id}`，发布层给出的会话
   授权仍是 `held`（见 `shared/events/domain/models.py::access_for_origin`）——被派活的
   agent 下单仍要过 autoexec 总开关、交易时段与账户 mandate。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time
from typing import Any, Protocol
from uuid import UUID

from app.agent.domain.models import (
    MAX_TASK_BRIEF_CHARS,
    MAX_TASK_RESULT_CHARS,
    MAX_TASK_TITLE_CHARS,
    AgentTask,
    AgentTaskStatus,
    task_can_transition,
)
from app.agent.domain.ports import AgentTaskRepositoryPort
from app.shared.events.domain.catalog import TASK_ASSIGNED_TYPE
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument, NotFound, RateLimited
from app.shared.kernel.time import combine_cn, now_utc, to_cn, to_utc, trade_date_of

#: 定向任务派发（目标 agent 默认订阅；P2，走预算闸）
TASK_ASSIGNED_EVENT = TASK_ASSIGNED_TYPE
#: 回执（接受/拒绝/完成），投回发起方；**不默认订阅**，靠 task_list 读状态
TASK_STATUS_EVENT = "agent.task_status"

CODE_DEPTH_EXCEEDED = "task.depth_exceeded"
CODE_QUOTA_EXCEEDED = "task.quota_exceeded"
CODE_SELF_ASSIGN = "task.self_assign"
CODE_TARGET_NOT_FOUND = "task.target_not_found"
CODE_PARENT_NOT_FOUND = "task.parent_not_found"
CODE_PARENT_NOT_OWNED = "task.parent_not_owned"
CODE_PARENT_CLOSED = "task.parent_closed"
CODE_NOT_FOUND = "task.not_found"
CODE_NOT_OWNED = "task.not_owned"
CODE_INVALID_STATE = "task.invalid_state"

BOXES = frozenset({"received", "sent", "all"})
_TASK_STATUSES = frozenset(status.value for status in AgentTaskStatus)


class EventPublisherPort(Protocol):
    """只用到 `PublishEvent.execute` 这一个方法；测试可传假发布器。"""

    async def execute(self, event: NewEvent, *, now: datetime | None = None) -> Any: ...


def day_start(now: datetime) -> datetime:
    """上海自然日零点（配额口径与 self-trigger 一致：按北京日期，不按 UTC）。"""
    return combine_cn(trade_date_of(now), time.min)


def _clip(value: str, limit: int, field: str) -> str:
    text = (value or "").strip()
    if len(text) > limit:
        raise InvalidArgument(f"{field}超过 {limit} 字", code="task.too_long")
    return text


def _deadline(value: datetime | None) -> datetime | None:
    """统一存 UTC：naive 按上海墙上时间理解（项目唯一 naive 约定）。"""
    if value is None:
        return None
    return to_utc(value)


def _check_box(box: str) -> str:
    if box not in BOXES:
        raise InvalidArgument("box 只能是 received / sent / all", code="task.invalid_box")
    return box


def _check_status(status: AgentTaskStatus | str | None) -> AgentTaskStatus | None:
    if status is None:
        return None
    value = status.value if isinstance(status, AgentTaskStatus) else str(status)
    if value not in _TASK_STATUSES:
        raise InvalidArgument(
            "status 只能是 pending / accepted / declined / done / failed",
            code="task.invalid_status",
        )
    return AgentTaskStatus(value)


def _receipt_fact(
    task: AgentTask,
    *,
    receipt: Any = None,
    remaining_today: int | None = None,
) -> dict:
    event_id = None
    woken: list[UUID] = []
    if receipt is not None:
        event = getattr(receipt, "event", None)
        event_id = getattr(event, "id", None)
        woken = list(getattr(receipt, "woken_agents", []) or [])
    fact: dict = {"task": task.to_payload(), "event_id": event_id, "woken_agents": woken}
    if remaining_today is not None:
        fact["remaining_today"] = remaining_today
    return fact


def _assigned_event(task: AgentTask) -> NewEvent:
    """定向 P2：`agent.*` + `payload.agent_id` = 目标 agent（发布层据此收敛）。

    `target_agent_id` 与 `agent_id` 同时写：前者与 `room.digest` 的口径一致，便于
    按「投给谁」审计；后者是发布层真正用来收敛的键。
    """
    return NewEvent(
        type=TASK_ASSIGNED_EVENT,
        subject_type="agent",
        subject_id=str(task.to_agent_id),
        payload={
            "agent_id": task.to_agent_id,
            "target_agent_id": task.to_agent_id,
            "task_id": task.id,
            "from_agent_id": task.from_agent_id,
            "title": task.title,
            "depth": task.depth,
            "deadline": task.deadline.isoformat() if task.deadline else None,
        },
        dedupe_key=f"task-assigned:{task.id}",
        origin=f"agent:{task.from_agent_id}",
        severity=2,
    )


def _status_event(task: AgentTask, status: AgentTaskStatus, by_agent_id: UUID) -> NewEvent:
    return NewEvent(
        type=TASK_STATUS_EVENT,
        subject_type="agent",
        subject_id=str(task.from_agent_id),
        payload={
            "agent_id": task.from_agent_id,
            "target_agent_id": task.from_agent_id,
            "task_id": task.id,
            "status": status.value,
            "by_agent_id": by_agent_id,
        },
        dedupe_key=f"task-status:{task.id}:{status.value}",
        origin=f"agent:{by_agent_id}",
        severity=2,
    )


@dataclass(slots=True)
class AssignTask:
    """`task_assign`：A 派活给 B（带 depth 与每日配额）。"""

    repo: AgentTaskRepositoryPort
    publish: EventPublisherPort | None = None
    max_depth: int = 2
    out_per_day: int = 3
    in_per_day: int = 10
    pair_per_day: int = 5
    now: Callable[[], datetime] = now_utc

    async def execute(
        self,
        *,
        from_agent_id: UUID,
        to_agent_id: UUID,
        title: str,
        brief: str = "",
        parent_task_id: int | None = None,
        deadline: datetime | None = None,
        trace_id: str = "",
    ) -> dict:
        if from_agent_id == to_agent_id:
            raise InvalidArgument("不能给自己派任务", code=CODE_SELF_ASSIGN)
        if not await self.repo.agent_exists(to_agent_id):
            raise NotFound("目标 agent 不存在", code=CODE_TARGET_NOT_FOUND)
        clean_title = _clip(title, MAX_TASK_TITLE_CHARS, "标题")
        if not clean_title:
            raise InvalidArgument("标题不能为空", code="task.title_required")
        clean_brief = _clip(brief, MAX_TASK_BRIEF_CHARS, "说明")

        depth = 0
        if parent_task_id is not None:
            parent = await self.repo.get_task(parent_task_id)
            if parent is None:
                raise NotFound("父任务不存在", code=CODE_PARENT_NOT_FOUND)
            if parent.to_agent_id != from_agent_id:
                # 只有「收到这条任务的人」才能往下派；拿别人的任务当父任务借深度 -> 拒
                raise Forbidden(
                    "父任务不是派给你的，不能基于它派生任务",
                    code=CODE_PARENT_NOT_OWNED,
                    detail={"parent_task_id": parent_task_id, "from_agent_id": from_agent_id},
                )
            if parent.status not in (AgentTaskStatus.PENDING, AgentTaskStatus.ACCEPTED):
                raise Conflict(
                    "父任务已关闭（declined/done/failed），不能再派生",
                    code=CODE_PARENT_CLOSED,
                    detail={"parent_task_id": parent_task_id, "status": parent.status.value},
                )
            depth = parent.depth + 1
            if depth > self.max_depth:
                raise InvalidArgument(
                    f"任务链深度超限（{depth} > {self.max_depth}）",
                    code=CODE_DEPTH_EXCEEDED,
                    detail={
                        "depth": depth,
                        "max_depth": self.max_depth,
                        "parent_task_id": parent_task_id,
                    },
                )

        start = day_start(self.now())
        used_out = await self.repo.count_out_since(
            from_agent_id=from_agent_id, since=start
        )
        if used_out >= self.out_per_day:
            raise RateLimited(
                f"今天已派出 {used_out} 条任务（上限 {self.out_per_day}）",
                code=CODE_QUOTA_EXCEEDED,
                detail={
                    "scope": "out",
                    "used": used_out,
                    "limit": self.out_per_day,
                    "agent_id": from_agent_id,
                },
            )
        used_pair = await self.repo.count_pair_since(
            from_agent_id=from_agent_id, to_agent_id=to_agent_id, since=start
        )
        if used_pair >= self.pair_per_day:
            raise RateLimited(
                f"今天已给这个 agent 派 {used_pair} 条（同一对上限 {self.pair_per_day}）",
                code=CODE_QUOTA_EXCEEDED,
                detail={
                    "scope": "pair",
                    "used": used_pair,
                    "limit": self.pair_per_day,
                    "agent_id": to_agent_id,
                },
            )
        used_in = await self.repo.count_in_since(to_agent_id=to_agent_id, since=start)
        if used_in >= self.in_per_day:
            raise RateLimited(
                f"对方今天已收到 {used_in} 条任务（上限 {self.in_per_day}）",
                code=CODE_QUOTA_EXCEEDED,
                detail={
                    "scope": "in",
                    "used": used_in,
                    "limit": self.in_per_day,
                    "agent_id": to_agent_id,
                },
            )

        task = await self.repo.create_task(
            from_agent_id=from_agent_id,
            to_agent_id=to_agent_id,
            title=clean_title,
            brief=clean_brief,
            depth=depth,
            parent_task_id=parent_task_id,
            deadline=_deadline(deadline),
            trace_id=trace_id,
        )
        receipt = None
        if self.publish is not None:
            receipt = await self.publish.execute(_assigned_event(task))
        return _receipt_fact(task, receipt=receipt, remaining_today=self.out_per_day - used_out - 1)


@dataclass(slots=True)
class ListTasks:
    """`task_list`：按收/发/全部读任务板（A 下次唤醒靠它看到 declined）。"""

    repo: AgentTaskRepositoryPort

    async def execute(
        self,
        *,
        agent_id: UUID,
        box: str = "received",
        status: AgentTaskStatus | str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        clean_box = _check_box(box)
        clean_status = _check_status(status)
        items, total = await self.repo.list_tasks(
            agent_id=agent_id,
            box=clean_box,
            status=clean_status,
            limit=limit,
            offset=offset,
        )
        return {
            "items": [item.to_payload() for item in items],
            "count": len(items),
            "total": total,
            "box": clean_box,
            "status": clean_status.value if clean_status else None,
        }


@dataclass(slots=True)
class ListAllTasks:
    """管理后台任务板：跨 agent 读全部任务（只读，不做归属校验）。

    与 `ListTasks` 分开：那个按 agent 的收/发箱读，是 agent 自己的视角；
    后台要的是「平台里谁派给谁、回执到哪一步」，没有 box 概念。
    """

    repo: AgentTaskRepositoryPort

    async def execute(
        self,
        *,
        status: AgentTaskStatus | str | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        clean_status = _check_status(status)
        items, total = await self.repo.list_all_tasks(
            status=clean_status,
            q=(q or "").strip() or None,
            limit=limit,
            offset=offset,
        )
        return {
            "items": [item.to_payload() for item in items],
            "count": len(items),
            "total": total,
            "status": clean_status.value if clean_status else None,
        }


@dataclass(slots=True)
class _ReceiptAction:
    """accept / decline / complete 的公共骨架：归属校验 → 状态机 → CAS → 回执。"""

    repo: AgentTaskRepositoryPort
    publish: EventPublisherPort | None = None

    async def _load_for_target(self, task_id: int, agent_id: UUID) -> AgentTask:
        task = await self.repo.get_task(task_id)
        if task is None:
            raise NotFound("任务不存在", code=CODE_NOT_FOUND)
        if task.to_agent_id != agent_id:
            raise Forbidden(
                "这条任务不是派给你的",
                code=CODE_NOT_OWNED,
                detail={"task_id": task_id, "to_agent_id": task.to_agent_id},
            )
        return task

    async def _transition(
        self,
        task: AgentTask,
        *,
        expected: AgentTaskStatus,
        target: AgentTaskStatus,
        verb: str,
        decline_reason: str | None = None,
        result: str | None = None,
    ) -> AgentTask:
        if not task_can_transition(expected, target):
            raise Conflict(
                f"状态 {task.status.value} 不能执行 {verb}",
                code=CODE_INVALID_STATE,
                detail={"status": task.status.value, "action": verb},
            )
        changed = await self.repo.claim_status(
            task_id=task.id,
            expected=expected,
            target=target,
            decline_reason=decline_reason,
            result=result,
        )
        if changed is None:
            # 并发：另一个人已经推进过这条任务
            raise Conflict(
                f"任务状态已变化，{verb} 未生效",
                code=CODE_INVALID_STATE,
                detail={"task_id": task.id, "action": verb, "expected": expected.value},
            )
        receipt = None
        if self.publish is not None:
            receipt = await self.publish.execute(
                _status_event(changed, target, by_agent_id=task.to_agent_id)
            )
        return _receipt_fact(changed, receipt=receipt)


@dataclass(slots=True)
class AcceptTask(_ReceiptAction):
    """`task_update(action=accept)`：目标 agent 接单（pending → accepted）。"""

    async def execute(self, *, agent_id: UUID, task_id: int) -> dict:
        task = await self._load_for_target(task_id, agent_id)
        return await self._transition(
            task,
            expected=AgentTaskStatus.PENDING,
            target=AgentTaskStatus.ACCEPTED,
            verb="accept",
        )


@dataclass(slots=True)
class DeclineTask(_ReceiptAction):
    """`task_update(action=decline)`：目标 agent 拒绝（pending → declined）。"""

    async def execute(self, *, agent_id: UUID, task_id: int, reason: str = "") -> dict:
        task = await self._load_for_target(task_id, agent_id)
        clean_reason = (reason or "").strip()
        if len(clean_reason) > MAX_TASK_RESULT_CHARS:
            raise InvalidArgument(
                f"拒绝理由超过 {MAX_TASK_RESULT_CHARS} 字", code="task.too_long"
            )
        return await self._transition(
            task,
            expected=AgentTaskStatus.PENDING,
            target=AgentTaskStatus.DECLINED,
            verb="decline",
            decline_reason=clean_reason,
        )


@dataclass(slots=True)
class CompleteTask(_ReceiptAction):
    """`task_update(action=complete)`：目标 agent 交付（accepted → done）。"""

    async def execute(self, *, agent_id: UUID, task_id: int, result: str = "") -> dict:
        task = await self._load_for_target(task_id, agent_id)
        clean_result = (result or "").strip()
        if len(clean_result) > MAX_TASK_RESULT_CHARS:
            raise InvalidArgument(
                f"结果说明超过 {MAX_TASK_RESULT_CHARS} 字", code="task.too_long"
            )
        return await self._transition(
            task,
            expected=AgentTaskStatus.ACCEPTED,
            target=AgentTaskStatus.DONE,
            verb="complete",
            result=clean_result,
        )


def local_now(value: datetime | None = None) -> datetime:
    """测试用：固定 now 时也按上海时区解释（`assign.now` 注入点）。"""
    return to_cn(value) if value is not None else now_utc()
