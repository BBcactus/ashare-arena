"""自主化 A/B 实验管理接口（Phase 5）。

- 管理端：分组列表 / 幂等分配 / 回滚（停用恢复全局默认）/ 指标报告；
- Agent / owner 只读：查询自己的实验分组与 effective flags。

权限沿用现有后台权限点：读 `agent:agent:read`，写 `agent:agent:write`。
写操作落 `admin.autonomy_experiment.*` 审计。报告只含聚合指标，不含 prompt 正文。
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict

from app.agent.application.autonomy_experiment import (
    DEFAULT_EXPERIMENT_KEY,
    assign_experiment,
    get_agent_assignment,
    list_assignments,
    resolve_autonomy_flags,
    rollback_experiment,
)
from app.agent.application.autonomy_experiment_report import GetAutonomyExperimentReport
from app.core.config import settings
from app.identity.api.admin_deps import require_admin
from app.identity.api.deps import AgentScopeDep
from app.identity.domain.admin import AdminPrincipal
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import to_utc

router = APIRouter(
    prefix="/api/v1/admin",
    tags=["admin-autonomy-experiments"],
    dependencies=[Depends(reject_unknown_query_params)],
)
agent_router = APIRouter(
    prefix="/api/v1",
    tags=["agent-autonomy-experiment"],
    dependencies=[Depends(reject_unknown_query_params)],
)

_ReadDep = Annotated[AdminPrincipal, Depends(require_admin("agent:agent:read"))]
_WriteDep = Annotated[AdminPrincipal, Depends(require_admin("agent:agent:write"))]


class AssignmentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: UUID
    arm: Literal["control", "treatment"]
    notes: str | None = None


class AssignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: UUID | None = None
    arm: Literal["control", "treatment"] | None = None
    notes: str | None = None
    assignments: list[AssignmentIn] | dict[str, Literal["control", "treatment"]] | None = None


class RollbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_ids: list[UUID] | None = None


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


def _actor(admin: AdminPrincipal) -> str:
    return admin.user.username or admin.user.id


def _assignments_payload(body: AssignRequest) -> Any:
    if body.assignments is not None:
        if body.agent_id is not None or body.arm is not None:
            raise InvalidArgument(
                "assignments 与 agent_id/arm 不能同时提供",
                code="experiment.assign_request_invalid",
            )
        if isinstance(body.assignments, list):
            return [
                {"agent_id": item.agent_id, "arm": item.arm, "notes": item.notes}
                for item in body.assignments
            ]
        return body.assignments
    if body.agent_id is None or body.arm is None:
        raise InvalidArgument(
            "需要提供 agent_id + arm，或 assignments",
            code="experiment.assign_request_invalid",
        )
    return [{"agent_id": body.agent_id, "arm": body.arm, "notes": body.notes}]


@router.get("/autonomy-experiments/{experiment_key}/assignments")
async def get_assignments(
    experiment_key: str,
    _admin: _ReadDep,
    include_inactive: bool = Query(default=False),
) -> dict[str, Any]:
    async with session_scope() as session:
        rows = await list_assignments(
            session, experiment_key, include_inactive=include_inactive
        )
    return api_ok(
        {"experiment_key": experiment_key, "assignments": rows, "count": len(rows)}
    )


@router.post("/autonomy-experiments/{experiment_key}/assign")
async def post_assign(
    experiment_key: str,
    body: AssignRequest,
    admin: _WriteDep,
) -> dict[str, Any]:
    payload = _assignments_payload(body)
    actor = _actor(admin)
    async with session_scope() as session:
        rows = await assign_experiment(
            session, experiment_key, payload, actor, notes=body.notes or ""
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.autonomy_experiment.assign",
                subject_type="autonomy_experiment",
                subject_id=experiment_key,
                result="success",
                detail={
                    "experiment_key": experiment_key,
                    "assigned": [
                        {"agent_id": row["agent_id"], "arm": row["arm"]} for row in rows
                    ],
                },
            ),
        )
    return api_ok(
        {"experiment_key": experiment_key, "assignments": rows, "count": len(rows)}
    )


@router.post("/autonomy-experiments/{experiment_key}/rollback")
async def post_rollback(
    experiment_key: str,
    admin: _WriteDep,
    body: RollbackRequest | None = None,
) -> dict[str, Any]:
    actor = _actor(admin)
    async with session_scope() as session:
        result = await rollback_experiment(
            session,
            experiment_key,
            agent_ids=body.agent_ids if body is not None else None,
            assigned_by=actor,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.autonomy_experiment.rollback",
                subject_type="autonomy_experiment",
                subject_id=experiment_key,
                result="success",
                detail=result,
            ),
        )
    return api_ok(result)


@router.get("/autonomy-experiments/{experiment_key}/report")
async def get_report(
    experiment_key: str,
    _admin: _ReadDep,
    since: str | None = Query(default=None),
    until: str | None = Query(default=None),
) -> dict[str, Any]:
    since_dt = _parse_time(since, "since")
    until_dt = _parse_time(until, "until")
    if since_dt and until_dt and since_dt > until_dt:
        raise InvalidArgument("since 不能晚于 until", detail={"field": "since"})
    report = await GetAutonomyExperimentReport().execute(
        experiment_key=experiment_key, since=since_dt, until=until_dt
    )
    return api_ok(report)


@agent_router.get("/agents/{agent_id}/autonomy-experiment")
async def get_agent_experiment(agent_id: UUID, scope: AgentScopeDep) -> dict[str, Any]:
    assert scope.agent_id == agent_id
    async with session_scope() as session:
        row = await get_agent_assignment(session, agent_id, DEFAULT_EXPERIMENT_KEY)
        flags = await resolve_autonomy_flags(
            session, agent_id, settings=settings, experiment_key=DEFAULT_EXPERIMENT_KEY
        )
    return api_ok(
        {
            "agent_id": str(agent_id),
            "experiment_key": DEFAULT_EXPERIMENT_KEY,
            "arm": flags.arm,
            "status": row["status"] if row else "unassigned",
            "assigned_at": row["assigned_at"] if row else None,
            "effective_flags": {
                "autonomy_promise_gate_enabled": flags.promise_gate_enabled,
                "autonomy_contest_prescriptions_enabled": flags.contest_prescriptions_enabled,
            },
            "global_defaults": {
                "autonomy_promise_gate_enabled": bool(
                    settings.autonomy_promise_gate_enabled
                ),
                "autonomy_contest_prescriptions_enabled": bool(
                    settings.autonomy_contest_prescriptions_enabled
                ),
            },
        }
    )


__all__ = ["agent_router", "router"]
