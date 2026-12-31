"""养蛊生态 API（Phase 4）。

- `POST /api/v1/contests/{contest_id}/ecosystem/evaluate`  管理员写权限，触发一次评估（默认落库）；
- `GET  /api/v1/contests/{contest_id}/ecosystem/latest`    管理员读权限，最新一日生态快照；
- `GET  /api/v1/contests/{contest_id}/ecosystem/history`   管理员读权限，历史快照（可按 agent_id 过滤）。

评估只输出建议（pool/tier/resource_multiplier/exploration_quota），**不修改** `capital_account`。
"""

from __future__ import annotations

from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from app.competition.application.contest_ecosystem import (
    EvaluateContestEcosystem,
    GetContestEcosystemHistory,
    GetContestEcosystemLatest,
)
from app.competition.infrastructure.ecosystem_repository import SqlContestEcosystemRepository
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.query import reject_unknown_query_params

router = APIRouter(
    prefix="/api/v1",
    tags=["competition-ecosystem"],
    dependencies=[Depends(reject_unknown_query_params)],
)

AdminReadDep = Annotated[AdminPrincipal, Depends(require_admin("contest:contest:read"))]
AdminWriteDep = Annotated[AdminPrincipal, Depends(require_admin("contest:contest:write"))]


class EcosystemEvaluateBody(BaseModel):
    trade_date: date | None = None
    apply_resources: bool = False
    dry_run: bool = False


@router.post("/contests/{contest_id}/ecosystem/evaluate")
async def evaluate_contest_ecosystem(
    contest_id: int,
    admin: AdminWriteDep,
    body: EcosystemEvaluateBody | None = None,
):
    payload = body or EcosystemEvaluateBody()
    async with session_scope() as session:
        result = await EvaluateContestEcosystem(
            SqlContestRepository(session), SqlContestEcosystemRepository(session)
        ).execute(
            contest_id,
            trade_date=payload.trade_date,
            commit=not payload.dry_run,
            persist=not payload.dry_run,
            apply_resources=payload.apply_resources,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=str(admin.user.id),
                action="contest.ecosystem.evaluate",
                subject_type="contest",
                subject_id=str(contest_id),
                result="success",
                detail={
                    "trade_date": result.get("trade_date"),
                    "count": result.get("count"),
                    "dry_run": payload.dry_run,
                    "apply_resources": payload.apply_resources,
                    "applied": bool(result.get("applied")),
                },
            ),
        )
    return api_ok(result)


@router.get("/contests/{contest_id}/ecosystem/latest")
async def contest_ecosystem_latest(contest_id: int, admin: AdminReadDep):
    async with session_scope() as session:
        result = await GetContestEcosystemLatest(
            SqlContestRepository(session), SqlContestEcosystemRepository(session)
        ).execute(contest_id)
    return api_ok(result)


@router.get("/contests/{contest_id}/ecosystem/history")
async def contest_ecosystem_history(
    contest_id: int,
    admin: AdminReadDep,
    agent_id: Annotated[UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
):
    async with session_scope() as session:
        result = await GetContestEcosystemHistory(
            SqlContestRepository(session), SqlContestEcosystemRepository(session)
        ).execute(contest_id, agent_id=agent_id, limit=limit)
    return api_ok(result)
