"""agent 订阅管理 REST：owner 与 agent 自己各一条入口。

两条入口共用 `application/subscription.py` 的校验与用例，区别只在身份与写入语义：

- `/my/agents/{agent_id}/subscription`：用户 JWT，只能动自己名下的 agent，整条替换；
- `/agent/subscription`：agent apikey，只能动自己，部分更新（MCP 工具走这里）。

别人的 agent 一律 404，不回显存在性（与 `/my/agents/*` 同一口径）。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.identity.api.deps import AgentIdentityDep, UserDep
from app.identity.application.preset_subscriptions import DescribeAgentPresets
from app.identity.infrastructure.role_catalog import SqlRoleCatalog
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.application.subscription import (
    GetAgentSubscription,
    UpdateAgentSubscription,
)
from app.shared.events.infrastructure.directory import SqlAgentDirectory
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import NotFound
from app.shared.kernel.query import reject_unknown_query_params

router = APIRouter(
    prefix="/api/v1", tags=["events"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)


async def _with_preset_context(session, agent, data: dict[str, Any]) -> dict[str, Any]:
    """给读订阅的响应补上「这条订阅哪来的 / 角色还建议订阅什么」（item 137）。

    api 层是唯一允许同时拿 identity 用例与 strategy 只读投影的地方（同 `user_routes`
    引 `shared/events` 的口径）；`shared/events` 的业务代码本身不依赖预设，所以这里
    拼装而不是塞进 `GetAgentSubscription`。
    """
    if agent is None:
        return data
    presets = await DescribeAgentPresets(SqlRoleCatalog(session)).execute(
        role=agent.role, playbook_id=agent.playbook_id, on=list(data.get("on") or [])
    )
    return {**data, **presets}


class SubscriptionBody(BaseModel):
    """owner 的整条替换：四个字段就是 `wake_policy` 的全部内容。"""

    on: list[str] = Field(..., description="事件类型或 `域.*` 通配，至少 1 个")
    where: dict[str, Any] = Field(default_factory=dict, description="payload 过滤条件")
    priority: int = Field(..., description="唤醒优先级 0=P0 / 1=P1 / 2=P2")
    budget: dict[str, Any] = Field(default_factory=dict, description="唤醒预算")


class SubscriptionPatchBody(BaseModel):
    """agent 的部分更新：只改传了的字段。"""

    on: list[str] | None = None
    where: dict[str, Any] | None = None
    priority: int | None = None
    budget: dict[str, Any] | None = None


async def _owned_agent_id(session, user, agent_id: int) -> int:
    """确认这个 agent 属于当前用户；不是就 404（与 `user_routes._owned_agent` 同口径）。"""
    if not await SqlAgentDirectory(session).owned_by(agent_id, user.user.id):
        raise NotFound("agent 不存在", code="agent.not_owned")
    return agent_id


@router.get("/my/agents/{agent_id}/subscription")
async def get_my_agent_subscription(user: UserDep, agent_id: int):
    """当前订阅 + 可订阅事件类型全量（用户端「订阅」页的一次性读）。

    附带 `sources` / `suggested_subscriptions`：每条订阅是角色预设、打法预设还是手动，
    以及角色还建议补哪几条（`subscription_preset` 见 `docs/event-catalog.md`）。
    """
    async with session_scope() as session:
        await _owned_agent_id(session, user, agent_id)
        data = await GetAgentSubscription(SqlEventStore(session)).execute(agent_id)
        agent = await SqlIdentityRepository(session).get_agent(agent_id)
        data = await _with_preset_context(session, agent, data)
    return api_ok(data)


@router.put("/my/agents/{agent_id}/subscription")
async def put_my_agent_subscription(
    user: UserDep, agent_id: int, body: SubscriptionBody
):
    """整条替换订阅；空 `on` / 未知类型 / 非法预算一律 422。"""
    async with session_scope() as session:
        await _owned_agent_id(session, user, agent_id)
        data = await UpdateAgentSubscription(SqlEventStore(session)).execute(
            agent_id=agent_id,
            on=body.on,
            where=body.where,
            priority=body.priority,
            budget=body.budget,
            partial=False,
            by=f"user:{user.username}",
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="agent.subscription.update",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail={
                    "source": "user",
                    "on": data["on"],
                    "where": data["where"],
                    "priority": data["priority"],
                    "budget": data["budget"],
                },
            ),
        )
        await session.commit()
        # 保存后仍要带来源与建议：前端把响应写回缓存，少了这两个键就退化成「全部手动」。
        data = await _with_preset_context(
            session,
            await SqlIdentityRepository(session).get_agent(agent_id),
            data,
        )
    return api_ok(data)


@router.get("/agent/subscription")
async def get_agent_subscription(identity: AgentIdentityDep):
    """agent 读自己的订阅（MCP `subscribe_list`），同带来源与建议。"""
    async with session_scope() as session:
        data = await GetAgentSubscription(SqlEventStore(session)).execute(
            identity.agent.id
        )
        data = await _with_preset_context(session, identity.agent, data)
    return api_ok(data)


@router.patch("/agent/subscription")
async def patch_agent_subscription(
    identity: AgentIdentityDep, body: SubscriptionPatchBody
):
    """agent 改自己的订阅（MCP `subscribe_update` 的部分更新）。"""
    changes = body.model_dump(exclude_unset=True)
    async with session_scope() as session:
        data = await UpdateAgentSubscription(SqlEventStore(session)).execute(
            agent_id=identity.agent.id,
            on=body.on,
            where=body.where,
            priority=body.priority,
            budget=body.budget,
            partial=True,
            by=f"agent:{identity.agent.id}",
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="agent.subscription.update",
                subject_type="agent",
                subject_id=str(identity.agent.id),
                result="success",
                detail={"source": "agent", "fields": sorted(changes)},
            ),
        )
        await session.commit()
        data = await _with_preset_context(
            session,
            await SqlIdentityRepository(session).get_agent(identity.agent.id),
            data,
        )
    return api_ok(data)
