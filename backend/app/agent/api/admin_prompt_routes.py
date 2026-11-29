"""管理后台：Agent prompt 审计读侧（`docs/prompt-management.md` §9）。

四个只读端点：轮次列表（不含正文）、详情（正文 + 分段切片）、两轮 diff、会话时间线。
鉴权走 Cookie + `require_admin("agent:prompt:read")`；详情按次写 `audit_log`，列表不写。

为什么读侧聚合放在 api 层：列表/详情/diff 要同时读 `run_prompt`（agent 域）和
`run_record`/`bridge_channel`（shared 与 identity），但都只是只读投影，没有业务规则，
放进 application 反而要造一个只有一个实现的跨域仓储。
"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.agent.application.prompt_audit import (
    detail_item,
    diff_payload,
    list_item,
    listener_payload,
    sessions_payload,
)
from app.agent.infrastructure.prompt_repository import SqlPromptReader
from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.pagination import attach_pagination
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import to_utc

router = APIRouter(
    prefix="/api/v1/admin",
    tags=["admin-prompt"],
    dependencies=[Depends(reject_unknown_query_params)],
)
_ReadDep = Annotated[AdminPrincipal, Depends(require_admin("agent:prompt:read"))]


def _parse_time(value: str | None, field: str) -> datetime | None:
    if not value:
        return None
    try:
        return to_utc(datetime.fromisoformat(value))
    except ValueError as exc:
        raise InvalidArgument(
            f"{field} 不是合法时间（ISO 8601）",
            detail={"field": field, "value": value},
        ) from exc


def _window(from_: str | None, to: str | None) -> tuple[datetime | None, datetime | None]:
    since = _parse_time(from_, "from")
    until = _parse_time(to, "to")
    if since and until and since > until:
        raise InvalidArgument("from 不能晚于 to", detail={"field": "from"})
    return since, until


@router.get("/agents/{agent_id}/prompts")
async def list_agent_prompts(
    agent_id: UUID,
    admin: _ReadDep,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    origin: str | None = Query(None, max_length=64),
    variant: str | None = Query(None, pattern="^(full|resume)$"),
    session_id: str | None = Query(None, max_length=200),
    run_id: int | None = Query(None, ge=1),
    from_: str | None = Query(None, alias="from"),
    to: str | None = Query(None),
) -> dict[str, Any]:
    since, until = _window(from_, to)
    async with session_scope() as session:
        reader = SqlPromptReader(session)
        rows, total = await reader.list_for_agent(
            agent_id,
            page=page,
            page_size=page_size,
            origin=origin,
            variant=variant,
            session_id=session_id,
            run_id=run_id,
            since=since,
            until=until,
        )
        listener = await reader.listener_state(agent_id)
    fact = {
        "items": [list_item(row) for row in rows],
        "listener": listener_payload(listener),
    }
    return api_ok(
        attach_pagination(fact, key="items", page=page, page_size=page_size, total=total)
    )


@router.get("/agents/{agent_id}/prompt-sessions")
async def list_agent_prompt_sessions(
    agent_id: UUID,
    admin: _ReadDep,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    from_: str | None = Query(None, alias="from"),
    to: str | None = Query(None),
) -> dict[str, Any]:
    since, until = _window(from_, to)
    async with session_scope() as session:
        reader = SqlPromptReader(session)
        runs, total = await reader.runs_for_agent(
            agent_id, page=page, page_size=page_size, since=since, until=until
        )
        prompts = await reader.prompts_for_sessions(
            agent_id, [run.session_id for run in runs]
        )
        audits = await reader.command_audits(agent_id, since=since, until=until)
        listener = await reader.listener_state(agent_id)
    fact = {
        "items": sessions_payload(runs, prompts, audits, listener=listener),
        "listener": listener_payload(listener),
    }
    return api_ok(
        attach_pagination(fact, key="items", page=page, page_size=page_size, total=total)
    )


@router.get("/prompts/diff")
async def diff_prompts(
    admin: _ReadDep,
    left: int = Query(..., ge=1),
    right: int = Query(..., ge=1),
) -> dict[str, Any]:
    async with session_scope() as session:
        reader = SqlPromptReader(session)
        left_row = await reader.get(left)
        right_row = await reader.get(right)
    if left_row is None or right_row is None:
        missing = left if left_row is None else right
        raise NotFound("prompt 快照不存在", detail={"prompt_id": missing})
    return api_ok(diff_payload(left_row, right_row))


@router.get("/prompts/{prompt_id}")
async def get_prompt(prompt_id: int, admin: _ReadDep) -> dict[str, Any]:
    async with session_scope() as session:
        reader = SqlPromptReader(session)
        row = await reader.get(prompt_id)
        if row is None:
            raise NotFound("prompt 快照不存在", detail={"prompt_id": prompt_id})
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.prompt.read",
                # 复用已登记的 subject_type：`prompt` 还没进前端审计枚举，本期不改前端
                # （任务约束）。按 agent 归属仍可筛到；prompt_id 放 detail。
                subject_type="agent",
                subject_id=str(row.agent_id),
                result="success",
                detail={
                    "prompt_id": prompt_id,
                    "session_id": row.session_id,
                    "variant": row.variant,
                    "attempt": row.attempt,
                    "content_chars": row.content_chars,
                },
            ),
        )
    return api_ok(detail_item(row))
