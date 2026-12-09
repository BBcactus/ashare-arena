"""选股请求 REST（设计 §6.5，链路 A）。

两套入口共用同一组用例：

- 用户侧 `/api/v1/screen/requests*`：JWT（`UserDep`），先校验 agent 属于当前用户；
- agent 侧 `/api/v1/agent/screen/requests/{request_id}/result`：apikey（`AgentIdentityDep`），
  只能提交 `agent_id == 调用者` 的请求，MCP `screen_result_submit` 就是打到这条路由。

前端不靠 `event_delivery` 轮询：`GET /screen/requests/{id}` 的状态就是唯一事实；
事件只落 `event` 表供控制台 / 审计。
"""
from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.agent.application.screen_requests import (
    CreateScreenRequest,
    GetScreenRequest,
    ListScreenRequests,
    RetryScreenRequest,
    SubmitScreenResult,
)
from app.agent.infrastructure.screen_request_repository import (
    SqlScreenRequestRepository,
)
from app.identity.api.deps import AgentIdentityDep, UserDep
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.events.application.publish import PublishEvent
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.result import ok as _tool_ok
from app.shared.kernel.trace import ensure_trace_id

router = APIRouter(
    prefix="/api/v1",
    tags=["screen"],
    dependencies=[Depends(reject_unknown_query_params)],
)


def ok(fact=None, **kwargs) -> dict:
    """`{fact,gap,evidence,as_of}` 塞进 REST envelope 的 data（与其它 agent 路由一致）。"""
    return api_ok(_tool_ok(fact, **kwargs).to_dict())


class CreateScreenRequestBody(BaseModel):
    agent_id: UUID = Field(description="目标 agent id（必须属于当前用户名下且 active）")
    question: str = Field(min_length=1, max_length=200, description="一句话选股需求")
    client_request_id: str | None = Field(
        default=None, max_length=64, description="客户端幂等键；重复提交返回原请求"
    )
    hint_trade_date: str | None = Field(
        default=None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="提示交易日 YYYY-MM-DD"
    )


class SubmitResultBody(BaseModel):
    status: str = Field(description="parsed / rejected / failed（expired 只能服务端写）")
    query: dict | None = Field(default=None, description="DSL：where / order_by / limit / …")
    conditions: list[dict] = Field(default_factory=list, description="逐条条件解释")
    unparsed: list[str] = Field(default_factory=list, description="未识别片段原文（rejected 必填）")
    confidence: float | None = Field(default=None, ge=0, le=1)
    note: str | None = Field(default=None, max_length=2000)


def _create_use_case(session) -> CreateScreenRequest:
    return CreateScreenRequest(
        SqlScreenRequestRepository(session),
        agents=SqlIdentityRepository(session),
        publish=PublishEvent(SqlEventStore(session)),
    )


# ---------------------------------------------------------------- 用户侧（JWT）


@router.post("/screen/requests")
async def create_screen_request(user: UserDep, body: CreateScreenRequestBody) -> dict:
    """用户一句话选股：落 `pending` + 发 `human.screen_request` 定向唤醒 agent。"""
    async with session_scope() as session:
        outcome = await _create_use_case(session).execute(
            user_id=user.user.id,
            agent_id=body.agent_id,
            question=body.question,
            client_request_id=body.client_request_id,
            hint_trade_date=body.hint_trade_date,
            trace_id=ensure_trace_id(),
        )
        await session.commit()
    return ok(outcome.fact, deduped=outcome.deduped)


@router.get("/screen/requests/{request_id}")
async def get_screen_request(user: UserDep, request_id: UUID) -> dict:
    """读单条请求状态；不存在 / 不属于当前用户一律 404（防枚举）。"""
    async with session_scope() as session:
        fact = await GetScreenRequest(
            SqlScreenRequestRepository(session), agents=SqlIdentityRepository(session)
        ).execute(user_id=user.user.id, request_id=request_id)
    return ok(fact)


@router.get("/screen/requests")
async def list_screen_requests(
    user: UserDep,
    agent_id: Annotated[UUID | None, Query(description="只看某个 agent")] = None,
    status: Annotated[
        str | None,
        Query(description="pending / parsed / rejected / expired / failed"),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict:
    async with session_scope() as session:
        rows = await ListScreenRequests(
            SqlScreenRequestRepository(session), agents=SqlIdentityRepository(session)
        ).execute(
            user_id=user.user.id,
            agent_id=agent_id,
            status=status,
            limit=limit,
        )
    return ok({"requests": rows, "total": len(rows)})


@router.post("/screen/requests/{request_id}/retry")
async def retry_screen_request(user: UserDep, request_id: UUID) -> dict:
    """重试 expired / failed / rejected 的请求（生成新 request_id，不覆盖历史行）。"""
    async with session_scope() as session:
        use_case = RetryScreenRequest(
            SqlScreenRequestRepository(session),
            agents=SqlIdentityRepository(session),
            create=_create_use_case(session),
        )
        outcome = await use_case.execute(
            user_id=user.user.id, request_id=request_id
        )
        await session.commit()
    return ok(outcome.fact, deduped=outcome.deduped)


# ---------------------------------------------------------------- agent 侧（apikey）


@router.post("/agent/screen/requests/{request_id}/result")
async def submit_screen_result(
    identity: AgentIdentityDep, request_id: UUID, body: SubmitResultBody
) -> dict:
    """agent 回传解析结果；只能提交 `agent_id == 调用者` 的请求。"""
    async with session_scope() as session:
        outcome = await SubmitScreenResult(
            SqlScreenRequestRepository(session),
            publish=PublishEvent(SqlEventStore(session)),
        ).execute(
            agent_id=identity.agent.id,
            request_id=request_id,
            status=body.status,
            query=body.query,
            conditions=body.conditions,
            unparsed=body.unparsed,
            confidence=body.confidence,
            note=body.note,
            trace_id=ensure_trace_id(),
        )
        await session.commit()
    return ok(outcome.fact, deduped=outcome.deduped)
