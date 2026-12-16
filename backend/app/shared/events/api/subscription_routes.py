"""agent 订阅管理 REST：owner 与 agent 自己各一条入口。

两条入口共用 `application/subscription.py` 的校验与用例，区别只在身份与写入语义：

- `/my/agents/{agent_id}/subscription`：用户 JWT，只能动自己名下的 agent，整条替换；
- `/agent/subscription`：agent apikey，只能动自己，部分更新（MCP 工具走这里）。

别人的 agent 一律 404，不回显存在性（与 `/my/agents/*` 同一口径）。
"""
from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from app.competition.domain.subscription import (
    CONTEST_SUBSCRIPTION_LOCKED_CODE,
    CONTEST_SUBSCRIPTION_LOCKED_MESSAGE,
)
from app.competition.infrastructure.subscription_lock import live_contest_subscription_locks
from app.core.config import settings
from app.identity.api.deps import AgentIdentityDep, UserDep
from app.identity.application.preset_subscriptions import DescribeAgentPresets
from app.identity.infrastructure.role_catalog import SqlRoleCatalog
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.application.publish import daily_wake_limit
from app.shared.events.application.subscription import (
    GetAgentSubscription,
    LockedSubscription,
    UpdateAgentSubscription,
)
from app.shared.events.domain.catalog import is_registered
from app.shared.events.domain.render import render_event
from app.shared.events.infrastructure.directory import SqlAgentDirectory
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import InvalidArgument, NotFound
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
    data["default_cooldown_seconds"] = {"market.news_flash": int(settings.news_wake_cooldown_seconds)}
    data["news_interval_seconds"] = settings.news_interval_seconds
    data["effective_max_wakes_per_day"] = daily_wake_limit(data["budget"])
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


class SubscriptionTypeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    market_feed: dict[str, Any] | None = None
    subscribed: StrictBool
    cooldown_seconds: StrictInt | None = Field(..., ge=0, le=2_147_483_647)


class SubscriptionBudgetBody(BaseModel):
    """运行预算的部分更新：只改传了的键；显式 `null` = 删掉该项、回落平台默认。

    `extra="forbid"`：预算里还有 `cooldown_seconds_by_type` / `market_feed` 这类结构化键，
    它们各有专用入口（`PUT .../subscription`、`PUT .../types/{type}`），从这条窄接口传进来
    只会让「只想改上限」的调用悄悄改坏别的键。
    """

    model_config = ConfigDict(extra="forbid")

    max_wakes_per_day: StrictInt | None = Field(None, ge=0)
    max_tokens_per_day: StrictInt | None = Field(None, ge=0)
    quiet_hours: list[StrictInt] | None = None
    coalesce_ms: StrictInt | None = Field(None, ge=0)
    #: 事件级别上限（按 severity 数值：0=P0 最急 / 2=P2 最不急）。缺省不过滤。
    max_severity: StrictInt | None = Field(None, ge=0, le=2)


async def _owned_agent_id(session, user, agent_id: UUID) -> UUID:
    """确认这个 agent 属于当前用户；不是就 404（与 `user_routes._owned_agent` 同口径）。"""
    if not await SqlAgentDirectory(session).owned_by(agent_id, user.user.id):
        raise NotFound("agent 不存在", code="agent.not_owned")
    return agent_id


async def _contest_subscription_locks(
    session, agent_id: UUID
) -> tuple[list[LockedSubscription], list[dict[str, Any]]]:
    """赛期内必须保留的比赛事件订阅（item 378）。

    判据（active 报名 + 比赛相位）在竞技领域算，事件中枢只收「这些类型不许拿掉」；
    这里把同一份事实翻译成两种形态：写给用例的 `LockedSubscription`，和给前端
    禁用开关用的 `locked_event_types` 字段。赛后自动解除——订阅行保留但不再上锁。
    """
    locks = await live_contest_subscription_locks(session, agent_id)
    locked: list[LockedSubscription] = []
    payload: list[dict[str, Any]] = []
    for lock in locks:
        for event_type in lock.event_types:
            detail = {**lock.to_detail(), "event_type": event_type}
            # 给前端的禁用原因随字段一起下发，避免前端再抄一份文案（漂移源）
            payload.append(
                {
                    **detail,
                    "code": CONTEST_SUBSCRIPTION_LOCKED_CODE,
                    "message": CONTEST_SUBSCRIPTION_LOCKED_MESSAGE,
                }
            )
            locked.append(
                LockedSubscription(
                    event_type=event_type,
                    code=CONTEST_SUBSCRIPTION_LOCKED_CODE,
                    message=CONTEST_SUBSCRIPTION_LOCKED_MESSAGE,
                    detail=detail,
                    # 所有 contest.* 的 payload 都带 contest_id（docs/event-catalog.md），
                    # 用它验 `where` 有没有把这个赛事顺手筛掉
                    probe={"contest_id": lock.contest_id},
                )
            )
    return locked, payload


@router.get("/my/agents/{agent_id}/subscription")
async def get_my_agent_subscription(user: UserDep, agent_id: UUID):
    """当前订阅 + 可订阅事件类型全量（用户端「订阅」页的一次性读）。

    附带 `sources` / `suggested_subscriptions`：每条订阅是角色预设、打法预设还是手动，
    以及角色还建议补哪几条（`subscription_preset` 见 `docs/event-catalog.md`）。
    """
    async with session_scope() as session:
        await _owned_agent_id(session, user, agent_id)
        data = await GetAgentSubscription(SqlEventStore(session)).execute(agent_id)
        agent = await SqlIdentityRepository(session).get_agent(agent_id)
        data = await _with_preset_context(session, agent, data)
        _, data["locked_event_types"] = await _contest_subscription_locks(session, agent_id)
    return api_ok(data)


@router.put("/my/agents/{agent_id}/subscription")
async def put_my_agent_subscription(
    user: UserDep, agent_id: UUID, body: SubscriptionBody
):
    """整条替换订阅；空 `on` / 未知类型 / 非法预算一律 422。"""
    async with session_scope() as session:
        await _owned_agent_id(session, user, agent_id)
        store = SqlEventStore(session)
        await store.lock_subscription_edit(agent_id)
        locked, _ = await _contest_subscription_locks(session, agent_id)
        data = await UpdateAgentSubscription(store).execute(
            agent_id=agent_id,
            on=body.on,
            where=body.where,
            priority=body.priority,
            budget=body.budget,
            partial=False,
            by=f"user:{user.username}",
            locked=locked,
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


@router.patch("/my/agents/{agent_id}/subscription/budget")
async def patch_my_subscription_budget(
    user: UserDep, agent_id: UUID, body: SubscriptionBudgetBody
):
    """Owner 改该 agent 的运行预算（唤醒上限 / token 上限 / 静默时段 / 合并窗口）。

    与 `PUT /subscription` 的区别：不动 `on` / `where` / `priority`，所以详情页齿轮和
    订阅 tab 可以各改各的，不会互相覆盖（整条 PUT 用的是前端缓存里的旧 `on`）。
    """
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise InvalidArgument("至少给一个预算项", code="agent.subscription_invalid")
    async with session_scope() as session:
        await _owned_agent_id(session, user, agent_id)
        store = SqlEventStore(session)
        await store.lock_subscription_edit(agent_id)
        data = await UpdateAgentSubscription(store).update_budget(
            agent_id, changes, by=f"user:{user.username}",
        )
        await audit_record(session, AuditRecord(
            actor_type="owner", actor_id=user.username, action="agent.subscription.update",
            subject_type="agent", subject_id=str(agent_id), result="success",
            detail={"source": "user", "budget": changes},
        ))
        data = await _with_preset_context(
            session, await SqlIdentityRepository(session).get_agent(agent_id), data
        )
        await session.commit()
    return api_ok(data)


@router.put("/my/agents/{agent_id}/subscription/types/{event_type}")
async def put_my_subscription_type(
    user: UserDep, agent_id: UUID, event_type: str, body: SubscriptionTypeBody
):
    async with session_scope() as session:
        await _owned_agent_id(session, user, agent_id)
        store = SqlEventStore(session)
        await store.lock_subscription_edit(agent_id)
        locked, _ = await _contest_subscription_locks(session, agent_id)
        data = await UpdateAgentSubscription(store).update_type(
            agent_id, event_type, **body.model_dump(), by=f"user:{user.username}",
            locked=locked,
        )
        await audit_record(session, AuditRecord(
            actor_type="owner", actor_id=user.username, action="agent.subscription.update",
            subject_type="agent", subject_id=str(agent_id), result="success",
            detail={"source": "user", "type": event_type, **body.model_dump()},
        ))
        data = await _with_preset_context(
            session, await SqlIdentityRepository(session).get_agent(agent_id), data
        )
        await session.commit()
    return api_ok(data)


@router.get("/my/agents/{agent_id}/subscription/types/{event_type}/events")
async def my_subscription_events(
    user: UserDep, agent_id: UUID, event_type: str,
    before_id: int | None = Query(None, ge=1), limit: int = Query(20, ge=1, le=100),
    delivery: Literal["all", "queued", "skipped"] = "all",
):
    async with session_scope() as session:
        await _owned_agent_id(session, user, agent_id)
        if not is_registered(event_type):
            raise InvalidArgument("未知事件类型")
        rows = await SqlEventStore(session).subscription_history(
            agent_id, event_type, before_id=before_id, limit=limit + 1, delivery=delivery,
        )
        receipts = await SqlEventStore(session).event_receipts_for(agent_id, [r[0].id for r in rows[:limit]])
    items = []
    for event, wake, reason, batch_size, digest_delivered_at in rows[:limit]:
        title, summary = render_event(event.type, event.payload)
        items.append({
            "event_id": event.id, "title": title, "summary": summary,
            "as_of": event.as_of, "created_at": event.created_at, "payload": event.payload,
            "wake_id": wake.id if wake else None, "wake_status": wake.status if wake else None,
            "queued_at": wake.created_at if wake else None, "claimed_at": wake.claimed_at if wake else None,
            "skip_reason": reason,
            # 静默期（quiet_hours）跳过的事件上次补看时间：NULL=还没补看（或非静默跳过）。
            "backlog_delivered_at": digest_delivered_at,
            "event_receipt": receipts.get(event.id),
            "news_batch_size": batch_size, "run_after": wake.run_after if wake else None,
        })
    return api_ok({"items": items, "next_before_id": items[-1]["event_id"] if len(rows) > limit else None})


@router.get("/agent/subscription")
async def get_agent_subscription(identity: AgentIdentityDep):
    """agent 读自己的订阅（MCP `subscribe_list`），同带来源与建议。"""
    async with session_scope() as session:
        data = await GetAgentSubscription(SqlEventStore(session)).execute(
            identity.agent.id
        )
        data = await _with_preset_context(session, identity.agent, data)
        _, data["locked_event_types"] = await _contest_subscription_locks(
            session, identity.agent.id
        )
    return api_ok(data)


@router.patch("/agent/subscription")
async def patch_agent_subscription(
    identity: AgentIdentityDep, body: SubscriptionPatchBody
):
    """agent 改自己的订阅（MCP `subscribe_update` 的部分更新）。"""
    changes = body.model_dump(exclude_unset=True)
    async with session_scope() as session:
        store = SqlEventStore(session)
        await store.lock_subscription_edit(identity.agent.id)
        locked, _ = await _contest_subscription_locks(session, identity.agent.id)
        data = await UpdateAgentSubscription(store).execute(
            agent_id=identity.agent.id,
            on=body.on,
            where=body.where,
            priority=body.priority,
            budget=body.budget,
            partial=True,
            by=f"agent:{identity.agent.id}",
            locked=locked,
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
