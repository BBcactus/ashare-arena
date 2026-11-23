"""analysis 域 REST：龙头候选池（只读）。

`/api/v1/analysis/candidates` 是打分结果的唯一出口：agent 研判、前端展示都读它，
不在这里重算（重算走 `RefreshCandidates` 用例，盘后由调度/手动触发）。
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.application.scoring import (
    GetCandidateDetail,
    GetCandidates,
)
from app.analysis.infrastructure.repository import SqlCandidateRepository
from app.shared.infra.db import get_session
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.query import TradeDateParam, reject_unknown_query_params

router = APIRouter(
    prefix="/api/v1/analysis",
    tags=["analysis"],
    # 未声明的查询参数直接 422，见 shared/kernel/query.py 的历史事故说明。
    dependencies=[Depends(reject_unknown_query_params)],
)

_SessionDep = Annotated[AsyncSession, Depends(get_session)]
#: 交易日参数：同时收 `trade_date`（规范名）与 `date`（历史别名），见 shared/kernel/query.py。
_DateQuery = TradeDateParam
_RoleQuery = Annotated[str | None, Query()]
_CodePath = Annotated[str, Path(pattern=r"^\d{6}$")]


def _repository(session: AsyncSession) -> SqlCandidateRepository:
    return SqlCandidateRepository(session)


@router.get("/candidates")
async def list_candidates(
    session: _SessionDep,
    trade_date: _DateQuery = None,
    role: _RoleQuery = None,
):
    """候选池（按 score 降序）。trade_date 缺省取最近一个已打分的交易日。"""
    result = await GetCandidates(_repository(session)).execute(trade_date, role)
    return api_ok(result.to_dict())


@router.get("/candidates/{code}")
async def get_candidate(
    session: _SessionDep,
    code: _CodePath,
    trade_date: _DateQuery = None,
):
    """单只候选详情：dims 各维度分 + reasons 打分理由。"""
    result = await GetCandidateDetail(_repository(session)).execute(code, trade_date)
    return api_ok(result.to_dict())
