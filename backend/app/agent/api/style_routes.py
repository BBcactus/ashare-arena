"""风格评估只读 API + 管理端计算触发（自主成长 Phase 3）。

路径（单 router，含 owner/self 与管理端）：

- ``GET /api/v1/agents/{agent_id}/style-report``：owner/self 只读报告。
- ``GET /api/v1/admin/agents/{agent_id}/style-report``：管理端只读报告。
- ``GET /api/v1/admin/style/evaluation-overview``：管理端汇总与分布。
- ``POST /api/v1/admin/style-evaluation/run``：管理端手动触发快照计算。
- ``GET/POST /api/v1/admin/style/mentor-benchmarks``：管理端维护导师基准映射。

只观察、不指导：响应不包含任何交易建议。无可靠导师映射时不输出数值相似度。
"""

from __future__ import annotations

from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.agent.application.style_evaluation import (
    DEFAULT_WINDOW_DAYS,
    ComputeStyleSnapshots,
    _profile_payload,
    get_agent_style_report,
    get_style_evaluation_overview,
)
from app.agent.infrastructure.models import MentorBenchmarkProfile
from app.identity.api.admin_deps import require_admin
from app.identity.api.deps import AgentScopeDep
from app.identity.domain.admin import AdminPrincipal
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.query import reject_unknown_query_params

router = APIRouter(prefix="/api/v1", tags=["style"])

_AdminReadDep = Annotated[AdminPrincipal, Depends(require_admin("agent:agent:read"))]
_AdminWriteDep = Annotated[AdminPrincipal, Depends(require_admin("agent:agent:write"))]


@router.get("/agents/{agent_id}/style-report")
async def read_agent_style_report(
    agent_id: UUID,
    scope: AgentScopeDep,
    history_limit: Annotated[int, Query(ge=1, le=100)] = 10,
) -> dict:
    """owner/self 读取 agent 风格评估报告（只读）。"""
    async with session_scope() as session:
        report = await get_agent_style_report(
            session, scope.agent_id, history_limit=history_limit
        )
    return api_ok(report)


@router.get(
    "/admin/agents/{agent_id}/style-report",
    tags=["admin-style"],
    dependencies=[Depends(reject_unknown_query_params)],
)
async def admin_read_agent_style_report(
    agent_id: UUID,
    admin: _AdminReadDep,
    history_limit: Annotated[int, Query(ge=1, le=100)] = 10,
) -> dict:
    """管理端读取 agent 风格评估报告（只读）。"""
    async with session_scope() as session:
        report = await get_agent_style_report(
            session, agent_id, history_limit=history_limit
        )
    return api_ok(report)


@router.get(
    "/admin/style/evaluation-overview",
    tags=["admin-style"],
    dependencies=[Depends(reject_unknown_query_params)],
)
async def admin_style_evaluation_overview(
    admin: _AdminReadDep,
    trade_date: Annotated[date | None, Query()] = None,
) -> dict:
    """管理端汇总所有参赛/活跃 agent 的最新风格快照与分布。"""
    async with session_scope() as session:
        overview = await get_style_evaluation_overview(session, trade_date=trade_date)
    return api_ok(overview)


class StyleEvaluationRunBody(BaseModel):
    trade_date: date | None = None
    agent_id: UUID | None = None
    window_days: int = Field(default=DEFAULT_WINDOW_DAYS, ge=1, le=120)


@router.post(
    "/admin/style-evaluation/run",
    tags=["admin-style"],
    dependencies=[Depends(reject_unknown_query_params)],
)
async def admin_run_style_evaluation(
    body: StyleEvaluationRunBody,
    admin: _AdminWriteDep,
) -> dict:
    """管理端手动触发风格快照计算（幂等 upsert）。"""
    async with session_scope() as session:
        result = await ComputeStyleSnapshots(session).run(
            trade_date=body.trade_date,
            agent_id=body.agent_id,
            window_days=body.window_days,
        )
    return api_ok(result)


class MentorBenchmarkBody(BaseModel):
    seat_code: str | None = None
    seat_name: str | None = None
    mentor_alias: str | None = None
    style_tags: list[str] = Field(default_factory=list)
    feature_distribution: dict[str, float] = Field(default_factory=dict)
    source: str = ""
    confidence: float = Field(ge=0.0, le=1.0)
    coverage_start: date | None = None
    coverage_end: date | None = None
    version: int = Field(default=1, ge=1)
    notes: str = ""
    is_active: bool = True


def _benchmark_payload(row: MentorBenchmarkProfile) -> dict:
    out = _profile_payload(row) or {}
    return {
        **out,
        "id": row.id,
        "seat_code": row.seat_code,
        "seat_name": row.seat_name,
        "mentor_alias": row.mentor_alias,
        "style_tags": list(row.style_tags or []),
        "feature_distribution": dict(row.feature_distribution or {}),
        "source": row.source,
        "confidence": float(row.confidence or 0.0),
        "coverage_start": row.coverage_start,
        "coverage_end": row.coverage_end,
        "version": row.version,
        "notes": row.notes,
        "is_active": row.is_active,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


@router.get(
    "/admin/style/mentor-benchmarks",
    tags=["admin-style"],
    dependencies=[Depends(reject_unknown_query_params)],
)
async def admin_list_mentor_benchmarks(
    admin: _AdminReadDep,
    mentor_alias: str | None = None,
    seat: str | None = None,
    active_only: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> dict:
    """管理端查看导师基准映射（只读）。"""
    async with session_scope() as session:
        stmt = select(MentorBenchmarkProfile).order_by(MentorBenchmarkProfile.id.desc())
        if active_only:
            stmt = stmt.where(MentorBenchmarkProfile.is_active.is_(True))
        if mentor_alias:
            stmt = stmt.where(MentorBenchmarkProfile.mentor_alias == mentor_alias)
        if seat:
            stmt = stmt.where(
                (MentorBenchmarkProfile.seat_code == seat)
                | (MentorBenchmarkProfile.seat_name == seat)
            )
        rows = (await session.execute(stmt.limit(limit))).scalars().all()
        items = [_benchmark_payload(row) for row in rows]
    return api_ok({"items": items, "count": len(items)})


@router.post("/admin/style/mentor-benchmarks", tags=["admin-style"])
async def admin_upsert_mentor_benchmark(
    body: MentorBenchmarkBody,
    admin: _AdminWriteDep,
) -> dict:
    """管理端新增/更新导师基准映射（按 seat_code + mentor_alias + version）。"""
    if not (body.seat_code or body.seat_name or body.mentor_alias):
        raise InvalidArgument(
            "至少提供 seat_code、seat_name 或 mentor_alias 之一", code="mentor.invalid"
        )
    if body.coverage_start and body.coverage_end and body.coverage_end < body.coverage_start:
        raise InvalidArgument("coverage_end 不能早于 coverage_start", code="mentor.invalid")
    async with session_scope() as session:
        stmt = select(MentorBenchmarkProfile).where(MentorBenchmarkProfile.version == body.version)
        stmt = stmt.where(
            MentorBenchmarkProfile.seat_code.is_(None)
            if body.seat_code is None
            else MentorBenchmarkProfile.seat_code == body.seat_code
        )
        stmt = stmt.where(
            MentorBenchmarkProfile.mentor_alias.is_(None)
            if body.mentor_alias is None
            else MentorBenchmarkProfile.mentor_alias == body.mentor_alias
        )
        row = (await session.execute(stmt.limit(1))).scalar_one_or_none()
        if row is None:
            row = MentorBenchmarkProfile(
                seat_code=body.seat_code,
                seat_name=body.seat_name,
                mentor_alias=body.mentor_alias,
                version=body.version,
                source=body.source,
            )
            session.add(row)
        row.seat_name = body.seat_name
        row.style_tags = list(body.style_tags)
        row.feature_distribution = dict(body.feature_distribution)
        row.source = body.source
        row.confidence = body.confidence
        row.coverage_start = body.coverage_start
        row.coverage_end = body.coverage_end
        row.notes = body.notes
        row.is_active = body.is_active
        await session.flush()
        await session.refresh(row)
        payload = _benchmark_payload(row)
    return api_ok({"benchmark": payload})
