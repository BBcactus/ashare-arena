"""管理后台：会话摘要任务健康（主动记忆 §11）。

只管「任务有没有卡住」——每条线的水位、状态、失败原因、跳过/失败/被替代计数，
**不返回摘要正文、不返回私聊消息**。要看正文得走 agent 自己的记忆文件接口
（owner 权限）或 `agent:prompt:read` 的上下文视图，后台默认不暴露私聊。

- `GET /admin/memory/digests/health`：全站最近 N 条会话线的健康总览
- `GET /admin/agents/{agent_id}/memory/digests`：单个 agent 的水位+条目索引（无正文）
- `POST /admin/agents/{agent_id}/memory/digests/retry`：清退避让 worker 立刻重试一条线

鉴权：读沿用 `agent:agent:read`，重试沿用 `task:job:run`（不再新造权限点）。重试写
`agent.memory.digest.retry` 审计，detail 只放 agent/line，不放消息内容。
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.agent.application.session_digest import (
    DigestHealth,
    ListSessionDigests,
    RetrySessionDigest,
)
from app.agent.infrastructure.session_digest_repository import SqlSessionDigestRepository
from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import NotFound
from app.shared.kernel.query import reject_unknown_query_params

router = APIRouter(
    prefix="/api/v1/admin",
    tags=["admin-memory"],
    dependencies=[Depends(reject_unknown_query_params)],
)
_ReadDep = Annotated[AdminPrincipal, Depends(require_admin("agent:agent:read"))]
_RunDep = Annotated[AdminPrincipal, Depends(require_admin("task:job:run"))]


@router.get("/memory/digests/health")
async def digest_health(_: _ReadDep, limit: Annotated[int, Query(ge=1, le=200)] = 50):
    """全站摘要任务健康：失败/待跑/运行中计数 + 每条线的水位与失败原因（无正文）。"""
    async with session_scope() as session:
        fact = await DigestHealth(SqlSessionDigestRepository(session)).execute(limit=limit)
    return api_ok(fact)


@router.get("/agents/{agent_id}/memory/digests")
async def agent_digests(
    agent_id: UUID,
    _: _ReadDep,
    line: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
):
    """单个 agent 的摘要水位与条目索引（path/区间/状态，不含正文）。"""
    async with session_scope() as session:
        fact = await ListSessionDigests(SqlSessionDigestRepository(session)).execute(
            agent_id, line=line, limit=limit
        )
    return api_ok(fact)


class DigestRetryBody(BaseModel):
    line: str = Field("", max_length=64, description="会话线，私聊主线为空串")


@router.post("/agents/{agent_id}/memory/digests/retry")
async def retry_digest(
    agent_id: UUID, body: DigestRetryBody, admin: _RunDep
):
    """手动重试：清掉退避与租约，下一轮 worker 立刻能捡起来（不直接生成）。"""
    async with session_scope() as session:
        repo = SqlSessionDigestRepository(session)
        state = await repo.get_state(agent_id, body.line)
        if state is None:
            raise NotFound("这条会话线还没有摘要记录", code="agent.memory.digest.not_found")
        changed = await RetrySessionDigest(repo).execute(agent_id, body.line)
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="agent.memory.digest.retry",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail={"line": body.line, "changed": changed},
            ),
        )
        await session.commit()
    return api_ok({"line": body.line, "retried": changed})
