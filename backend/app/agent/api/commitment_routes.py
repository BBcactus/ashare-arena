"""承诺履约 REST：用户端 / 管理端只读证据，Agent 通道创建与收尾。

作用域一律服务端解析：用户 JWT 走 `AgentScopeDep`（路径 `agent_id` 必须归属本人），
agent apikey/dev 走 `AgentIdentityDep`（只能操作自己）。请求体不接受 owner/agent 自报。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.agent.application.commitments import (
    CancelCommitment,
    CreateCommitment,
    GrantReadOnlyTool,
    LinkCommitmentReply,
    ListCommitments,
    ListReadOnlyTools,
    RescheduleCommitment,
    RevokeReadOnlyTool,
)
from app.agent.application.utterance_actions import (
    link_promise_action,
    open_promise_action_exists,
)
from app.agent.domain.commitment import Cadence
from app.agent.infrastructure.commitment_repository import (
    SqlCommitmentEvidenceRepository,
)
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.identity.api.deps import AgentIdentityDep, AgentScopeDep
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.result import ok as _tool_ok
from app.shared.kernel.schemas import AwareDateTime
from app.shared.kernel.trace import get_trace_id

router = APIRouter(
    prefix="/api/v1",
    tags=["commitment"],
    dependencies=[Depends(reject_unknown_query_params)],
)


def ok(fact=None, **kwargs) -> dict:
    return api_ok(_tool_ok(fact, **kwargs).to_dict())


class CommitmentBody(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    due_at: AwareDateTime
    cadence: Cadence = Cadence.ONCE
    cadence_weekday: int | None = Field(
        None,
        ge=1,
        le=7,
        description="仅 cadence=weekly 必填：ISO 周几 1=周一…7=周日（北京时间）；其余节奏不得传",
    )
    execution_window_seconds: int = Field(3600, ge=60, le=86400)
    required_tools: list[str] = Field(default_factory=list, max_length=20)
    required_artifacts: list[str] = Field(default_factory=list, max_length=20)
    data_window_start: AwareDateTime | None = None
    data_window_end: AwareDateTime | None = None
    source_message_id: int | None = None
    reply_message_id: int | None = None
    room_id: int | None = None


class RescheduleBody(CommitmentBody):
    """改期沿用创建体（含 data_window / reply_message_id）。"""




class ReplyBody(BaseModel):
    reply_message_id: int = Field(..., ge=1)


class ToolBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    label: str = Field("", max_length=120)


async def _create(
    *,
    agent_id: UUID,
    owner_user_id: UUID | None,
    body: CommitmentBody,
    now: datetime | None = None,
    promise_id: int | None = None,
) -> dict:
    async with session_scope() as session:
        if promise_id is not None and not await open_promise_action_exists(
            session, agent_id=agent_id, action_id=promise_id
        ):
            raise InvalidArgument(
                "promise_id 不存在、不是本 agent 的承诺草稿或已处理",
                code="promise.not_open",
                detail={"promise_id": promise_id},
            )
        fact = await CreateCommitment(SqlAgentRepository(session)).execute(
            agent_id=agent_id,
            owner_user_id=owner_user_id,
            room_id=body.room_id,
            title=body.title,
            due_at=body.due_at,
            cadence=body.cadence,
            cadence_weekday=body.cadence_weekday,
            execution_window=timedelta(seconds=body.execution_window_seconds),
            required_tools=body.required_tools,
            required_artifacts=body.required_artifacts,
            data_window_start=body.data_window_start,
            data_window_end=body.data_window_end,
            source_message_id=body.source_message_id,
            reply_message_id=body.reply_message_id,
            now=now,
        )
        linked = False
        if promise_id is not None:
            linked = await link_promise_action(
                session,
                agent_id=agent_id,
                action_id=promise_id,
                commitment_id=fact["commitment"]["commitment_id"],
                now=now,
            )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(agent_id),
                action="commitment.create",
                subject_type="agent_commitment",
                subject_id=fact["commitment"]["commitment_id"],
                result="success",
                detail={
                    "title": body.title,
                    "cadence": body.cadence.value,
                    "cadence_weekday": body.cadence_weekday,
                    "due_at": body.due_at.isoformat(),
                    "scheduled": fact["scheduled"],
                    "promise_id": promise_id,
                    "promise_linked": linked,
                },
                trace_id=get_trace_id(),
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_commitment + agenda_item 已落库")


# ------------------------------------------------------------ 用户 / 双通道


@router.get("/agents/{agent_id}/commitments")
async def list_commitments(
    agent_id: UUID,
    scope: AgentScopeDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
):
    async with session_scope() as session:
        fact = await ListCommitments(
            SqlAgentRepository(session), SqlCommitmentEvidenceRepository(session)
        ).execute(
            agent_id=scope.agent_id,
            owner_user_id=scope.user_id,
            limit=limit,
        )
    return ok(fact=fact, evidence="agenda_item + run_record + 工具/产物/回执")


@router.post("/agents/{agent_id}/commitments")
async def create_commitment(
    agent_id: UUID, body: CommitmentBody, scope: AgentScopeDep
):
    return await _create(agent_id=scope.agent_id, owner_user_id=scope.user_id, body=body)


@router.post("/agents/{agent_id}/commitments/{commitment_id}/cancel")
async def cancel_commitment(
    agent_id: UUID, commitment_id: str, scope: AgentScopeDep
):
    async with session_scope() as session:
        fact = await CancelCommitment(
            SqlAgentRepository(session), SqlCommitmentEvidenceRepository(session)
        ).execute(
            commitment_id=commitment_id,
            agent_id=scope.agent_id,
            owner_user_id=scope.user_id,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner" if scope.actor == "owner" else "agent",
                actor_id=str(scope.user_id or scope.agent_id),
                action="commitment.cancel",
                subject_type="agent_commitment",
                subject_id=commitment_id,
                result="success",
                detail={},
                trace_id=get_trace_id(),
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_commitment.canceled_at 已写入")


@router.post("/agents/{agent_id}/commitments/{commitment_id}/reschedule")
async def reschedule_commitment(
    agent_id: UUID, commitment_id: str, body: RescheduleBody, scope: AgentScopeDep
):
    async with session_scope() as session:
        repo = SqlAgentRepository(session)
        fact = await RescheduleCommitment(
            repo, SqlCommitmentEvidenceRepository(session), CreateCommitment(repo)
        ).execute(
            commitment_id=commitment_id,
            agent_id=scope.agent_id,
            owner_user_id=scope.user_id,
            room_id=body.room_id,
            title=body.title,
            due_at=body.due_at,
            cadence=body.cadence,
            cadence_weekday=body.cadence_weekday,
            execution_window=timedelta(seconds=body.execution_window_seconds),
            required_tools=body.required_tools,
            required_artifacts=body.required_artifacts,
            data_window_start=body.data_window_start,
            data_window_end=body.data_window_end,
            reply_message_id=body.reply_message_id,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner" if scope.actor == "owner" else "agent",
                actor_id=str(scope.user_id or scope.agent_id),
                action="commitment.reschedule",
                subject_type="agent_commitment",
                subject_id=commitment_id,
                result="success",
                detail={
                    "new_id": fact["commitment"]["commitment_id"],
                    "cadence": body.cadence.value,
                    "cadence_weekday": body.cadence_weekday,
                },
                trace_id=get_trace_id(),
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="旧承诺 superseded_by + 新议程已落库")


@router.get("/agents/{agent_id}/readonly-tools")
async def list_readonly_tools(agent_id: UUID, scope: AgentScopeDep):
    async with session_scope() as session:
        fact = await ListReadOnlyTools(SqlAgentRepository(session)).execute(
            agent_id=scope.agent_id
        )
    return ok(fact=fact, evidence="agent_readonly_tool 授权表 + 内置只读清单")


class GrantBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    label: str = Field("", max_length=120)


@router.post("/agents/{agent_id}/readonly-tools")
async def grant_readonly_tool(agent_id: UUID, body: GrantBody, scope: AgentScopeDep):
    if scope.actor != "owner" or scope.user_id is None:
        from app.shared.kernel.errors import Forbidden

        raise Forbidden("只有 owner 能授权自建只读工具", code="commitment.owner_required")
    async with session_scope() as session:
        fact = await GrantReadOnlyTool(SqlAgentRepository(session)).execute(
            agent_id=scope.agent_id, owner_user_id=scope.user_id, name=body.name, label=body.label
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(scope.user_id),
                action="commitment.tool_grant",
                subject_type="agent",
                subject_id=str(scope.agent_id),
                result="success",
                detail={"name": body.name},
                trace_id=get_trace_id(),
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_readonly_tool 已登记名字（不存命令）")


@router.delete("/agents/{agent_id}/readonly-tools/{name}")
async def revoke_readonly_tool(agent_id: UUID, name: str, scope: AgentScopeDep):
    if scope.actor != "owner" or scope.user_id is None:
        from app.shared.kernel.errors import Forbidden

        raise Forbidden("只有 owner 能撤销自建只读工具", code="commitment.owner_required")
    async with session_scope() as session:
        fact = await RevokeReadOnlyTool(
            SqlAgentRepository(session), SqlCommitmentEvidenceRepository(session)
        ).execute(agent_id=scope.agent_id, name=name)
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(scope.user_id),
                action="commitment.tool_revoke",
                subject_type="agent",
                subject_id=str(scope.agent_id),
                result="success",
                detail={"name": name},
                trace_id=get_trace_id(),
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_readonly_tool.revoked_at 已写入")


# ---------------------------------------------------------------- Agent 通道


@router.get("/commitments")
async def agent_list_commitments(
    identity: AgentIdentityDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
):
    async with session_scope() as session:
        fact = await ListCommitments(
            SqlAgentRepository(session), SqlCommitmentEvidenceRepository(session)
        ).execute(
            agent_id=identity.agent.id,
            owner_user_id=identity.agent.owner_user_id,
            limit=limit,
        )
    return ok(fact=fact, evidence="agent_commitment + 运行/工具/产物证据")


@router.post("/commitments")
async def agent_create_commitment(body: CommitmentBody, identity: AgentIdentityDep):
    return await _create(
        agent_id=identity.agent.id,
        owner_user_id=identity.agent.owner_user_id,
        body=body,
    )


class PromiseCreateBody(CommitmentBody):
    """简化承诺登记：在 commitment 字段上只加 promise_id 关闭对应的口头承诺草稿。"""

    promise_id: int | None = Field(None, ge=1, description="平台抽取的承诺草稿 id")


@router.post("/promises")
async def agent_create_promise(body: PromiseCreateBody, identity: AgentIdentityDep):
    """一键登记承诺（commitment_add 的轻量入口）：生成可核验承诺并关闭草稿。"""
    payload = CommitmentBody.model_validate(body.model_dump(exclude={"promise_id"}))
    return await _create(
        agent_id=identity.agent.id,
        owner_user_id=identity.agent.owner_user_id,
        body=payload,
        promise_id=body.promise_id,
    )


@router.post("/commitments/{commitment_id}/cancel")
async def agent_cancel_commitment(commitment_id: str, identity: AgentIdentityDep):
    async with session_scope() as session:
        fact = await CancelCommitment(
            SqlAgentRepository(session), SqlCommitmentEvidenceRepository(session)
        ).execute(
            commitment_id=commitment_id,
            agent_id=identity.agent.id,
            owner_user_id=identity.agent.owner_user_id,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="commitment.cancel",
                subject_type="agent_commitment",
                subject_id=commitment_id,
                result="success",
                detail={},
                trace_id=get_trace_id(),
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_commitment.canceled_at 已写入")


@router.post("/commitments/{commitment_id}/reply")
async def link_commitment_reply(
    commitment_id: str, body: ReplyBody, identity: AgentIdentityDep
):
    async with session_scope() as session:
        fact = await LinkCommitmentReply(SqlAgentRepository(session)).execute(
            commitment_id=commitment_id,
            agent_id=identity.agent.id,
            owner_user_id=identity.agent.owner_user_id,
            reply_message_id=body.reply_message_id,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="commitment.reply_link",
                subject_type="agent_commitment",
                subject_id=commitment_id,
                result="success",
                detail={"reply_message_id": body.reply_message_id},
                trace_id=get_trace_id(),
            ),
        )
        await session.commit()
    return ok(fact=fact, evidence="agent_commitment.reply_message_id 已关联")


@router.get("/commitments/readonly-tools")
async def agent_list_readonly_tools(identity: AgentIdentityDep):
    async with session_scope() as session:
        fact = await ListReadOnlyTools(SqlAgentRepository(session)).execute(
            agent_id=identity.agent.id
        )
    return ok(fact=fact, evidence="agent_readonly_tool + 内置只读清单")


__all__ = ["router"]
