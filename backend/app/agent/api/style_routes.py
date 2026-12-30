"""风格评估只读 API + 管理端计算触发（自主成长 Phase 3）。

路径（单 router，含 owner/self 与管理端）：

- ``GET /api/v1/agents/{agent_id}/style-report``：owner/self 只读报告。
- ``GET /api/v1/admin/agents/{agent_id}/style-report``：管理端只读报告。
- ``GET /api/v1/admin/style/evaluation-overview``：管理端汇总与分布。
- ``POST /api/v1/admin/style-evaluation/run``：管理端手动触发快照计算。

只观察、不指导：响应不包含任何交易建议。无可靠导师映射时不输出数值相似度。
"""

from __future__ import annotations

from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.agent.application.style_evaluation import (
    DEFAULT_WINDOW_DAYS,
    ComputeStyleSnapshots,
    get_agent_style_report,
    get_style_evaluation_overview,
)
from app.identity.api.admin_deps import require_admin
from app.identity.api.deps import AgentScopeDep
from app.identity.domain.admin import AdminPrincipal
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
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
