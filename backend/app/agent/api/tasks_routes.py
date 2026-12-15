"""agent 任务板 REST（item 111 / S5）。

两套入口共用同一组用例：

- agent 侧 `/api/v1/agent/tasks*`：apikey（`AgentIdentityDep`），MCP 五个 task_* 工具
  就是打到这些路由；
- owner 侧 `/api/v1/my/agents/{agent_id}/tasks`：JWT（`UserDep`），先过 `GetMyAgent`
  归属校验（别人的 agent → 404，不泄露存在性）。

写操作都落 audit（append-only），`task_assign` 的审计与业务行同一事务提交。
"""
from __future__ import annotations

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.agent.application.tasks import (
    AcceptTask,
    AssignTask,
    CompleteTask,
    DeclineTask,
    ListTasks,
)
from app.agent.domain.models import (
    MAX_TASK_BRIEF_CHARS,
    MAX_TASK_RESULT_CHARS,
    MAX_TASK_TITLE_CHARS,
)
from app.agent.infrastructure.task_repository import SqlAgentTaskRepository
from app.core.config import settings
from app.identity.api.deps import AgentIdentityDep, UserDep
from app.identity.application.users import GetMyAgent
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.application.publish import PublishEvent
from app.shared.events.infrastructure.directory import SqlDeliveryScope
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.result import ok as _tool_ok
from app.shared.kernel.trace import ensure_trace_id

router = APIRouter(
    prefix="/api/v1",
    tags=["agent-tasks"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)


def ok(fact=None, **kwargs) -> dict:
    """`{fact,gap,evidence,as_of}` 塞进 REST envelope 的 data（与其它 agent 路由一致）。"""
    return api_ok(_tool_ok(fact, **kwargs).to_dict())


def _publisher(session) -> PublishEvent:
    """任务事件跨 agent 投递：必须带投递授权投影（同 owner / 同房间才放行）。"""
    return PublishEvent(
        SqlEventStore(session), delivery_scope=SqlDeliveryScope(session)
    )


def _assigner(repo: SqlAgentTaskRepository, session) -> AssignTask:
    return AssignTask(
        repo,
        publish=_publisher(session),
        max_depth=settings.task_max_depth,
        out_per_day=settings.task_out_per_day,
        in_per_day=settings.task_in_per_day,
        pair_per_day=settings.task_pair_per_day,
    )


def _audit(
    *,
    actor_type: str,
    actor_id: str,
    action: str,
    task_id: int,
    result: str = "success",
    detail: dict | None = None,
) -> AuditRecord:
    return AuditRecord(
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        subject_type="agent_task",
        subject_id=str(task_id),
        result=result,
        detail=detail or {},
    )


class TaskAssignBody(BaseModel):
    to_agent_id: UUID = Field(description="目标 agent id")
    title: str = Field(min_length=1, max_length=MAX_TASK_TITLE_CHARS)
    brief: str = Field(default="", max_length=MAX_TASK_BRIEF_CHARS)
    parent_task_id: int | None = Field(default=None, gt=0)
    deadline: datetime | None = None


class TaskDeclineBody(BaseModel):
    reason: str = Field(default="", max_length=MAX_TASK_RESULT_CHARS)


class TaskCompleteBody(BaseModel):
    result: str = Field(default="", max_length=MAX_TASK_RESULT_CHARS)


# ---------------------------------------------------------------- agent 侧


@router.post("/agent/tasks")
async def assign_task(identity: AgentIdentityDep, body: TaskAssignBody) -> dict:
    """派一条任务给另一个 agent（depth 由 parent_task_id 推出，超限拒）。"""
    async with session_scope() as session:
        repo = SqlAgentTaskRepository(session)
        fact = await _assigner(repo, session).execute(
            from_agent_id=identity.agent.id,
            to_agent_id=body.to_agent_id,
            title=body.title,
            brief=body.brief,
            parent_task_id=body.parent_task_id,
            deadline=body.deadline,
            trace_id=ensure_trace_id(),
        )
        task = fact["task"]
        await audit_record(
            session,
            _audit(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="task.assign",
                task_id=task["id"],
                detail={
                    "to_agent_id": task["to_agent_id"],
                    "title": task["title"],
                    "depth": task["depth"],
                    "parent_task_id": task["parent_task_id"],
                    "woken_agents": fact["woken_agents"],
                },
            ),
        )
        await session.commit()
    return ok(fact)


@router.get("/agent/tasks")
async def list_tasks(
    identity: AgentIdentityDep,
    box: str = Query("received", description="received（收到）/ sent（发出）/ all"),
    status: str | None = Query(None, description="pending / accepted / declined / done / failed"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    """读自己的任务板；`box=received` 默认，按创建时间倒序。"""
    async with session_scope() as session:
        fact = await ListTasks(SqlAgentTaskRepository(session)).execute(
            agent_id=identity.agent.id,
            box=box,
            status=status,
            limit=limit,
            offset=offset,
        )
    return ok(fact)


@router.post("/agent/tasks/{task_id}/accept")
async def accept_task(identity: AgentIdentityDep, task_id: int) -> dict:
    async with session_scope() as session:
        repo = SqlAgentTaskRepository(session)
        fact = await AcceptTask(
            repo, publish=_publisher(session)
        ).execute(agent_id=identity.agent.id, task_id=task_id)
        await audit_record(
            session,
            _audit(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="task.accept",
                task_id=task_id,
                detail={"status": fact["task"]["status"]},
            ),
        )
        await session.commit()
    return ok(fact)


@router.post("/agent/tasks/{task_id}/decline")
async def decline_task(
    identity: AgentIdentityDep, task_id: int, body: TaskDeclineBody
) -> dict:
    async with session_scope() as session:
        repo = SqlAgentTaskRepository(session)
        fact = await DeclineTask(
            repo, publish=_publisher(session)
        ).execute(agent_id=identity.agent.id, task_id=task_id, reason=body.reason)
        await audit_record(
            session,
            _audit(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="task.decline",
                task_id=task_id,
                detail={"status": fact["task"]["status"], "reason": body.reason[:200]},
            ),
        )
        await session.commit()
    return ok(fact)


@router.post("/agent/tasks/{task_id}/complete")
async def complete_task(
    identity: AgentIdentityDep, task_id: int, body: TaskCompleteBody
) -> dict:
    async with session_scope() as session:
        repo = SqlAgentTaskRepository(session)
        fact = await CompleteTask(
            repo, publish=_publisher(session)
        ).execute(agent_id=identity.agent.id, task_id=task_id, result=body.result)
        await audit_record(
            session,
            _audit(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="task.complete",
                task_id=task_id,
                detail={"status": fact["task"]["status"]},
            ),
        )
        await session.commit()
    return ok(fact)


# ---------------------------------------------------------------- owner 侧


@router.get("/my/agents/{agent_id}/tasks")
async def my_agent_tasks(
    user: UserDep,
    agent_id: UUID,
    box: str = Query("received", description="received / sent / all"),
    status: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    """owner 看某个 agent 的任务板（发起/收到/状态）；别人的 agent → 404。"""
    async with session_scope() as session:
        await GetMyAgent(SqlIdentityRepository(session)).execute(
            user.user.id, agent_id, include_deleted=True
        )
        fact = await ListTasks(SqlAgentTaskRepository(session)).execute(
            agent_id=agent_id,
            box=box,
            status=status,
            limit=limit,
            offset=offset,
        )
    return ok(fact)
