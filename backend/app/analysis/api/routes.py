"""analysis 域 REST：龙头候选池（只读）。

`/api/v1/analysis/candidates` 是打分结果的唯一出口：agent 研判、前端展示都读它，
不在这里重算（重算走 `RefreshCandidates` 用例，盘后由调度/手动触发）。
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.application.pattern_screen import (
    ScreenPatterns,
    ScreenRequest,
)
from app.analysis.application.scoring import (
    GetCandidateDetail,
    GetCandidates,
)
from app.analysis.domain.patterns import PatternOptions
from app.analysis.infrastructure.pattern_repository import SqlPatternMarket
from app.analysis.infrastructure.repository import SqlCandidateRepository
from app.shared.infra.db import get_session
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, page_fact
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
_PageQuery = Annotated[int, Query(ge=1)]
_PageSizeQuery = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]
_ConditionsQuery = Annotated[
    str,
    Query(min_length=1, description="逗号分隔的条件名，如 above_ma5,volume_breakout"),
]
_MatchQuery = Annotated[str, Query(pattern="^(all|any)$")]
_PatternSortQuery = Annotated[
    str, Query(pattern="^(change_pct|volume_ratio|amount|close|hit_count|code)$")
]
_DirectionQuery = Annotated[str, Query(pattern="^(asc|desc)$")]
_VolRatioQuery = Annotated[float, Query(ge=1, le=20)]
_VolWindowQuery = Annotated[int, Query(ge=1, le=60)]
_HighWindowQuery = Annotated[int, Query(ge=1, le=60)]
_PullbackDaysQuery = Annotated[int, Query(ge=1, le=60)]
_PullbackMaQuery = Annotated[int, Query(ge=1, le=60)]
_MinLimitDaysQuery = Annotated[int, Query(ge=1, le=10)]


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


@router.get("/patterns")
async def screen_patterns(
    session: _SessionDep,
    conditions: _ConditionsQuery,
    trade_date: _DateQuery = None,
    match: _MatchQuery = "all",
    sort: _PatternSortQuery = "change_pct",
    direction: _DirectionQuery = "desc",
    page: _PageQuery = 1,
    page_size: _PageSizeQuery = DEFAULT_PAGE_SIZE,
    vol_ratio: _VolRatioQuery = 2.0,
    vol_window: _VolWindowQuery = 5,
    high_window: _HighWindowQuery = 20,
    pullback_days: _PullbackDaysQuery = 10,
    pullback_ma: _PullbackMaQuery = 5,
    min_limit_days: _MinLimitDaysQuery = 1,
):
    """形态筛选：条件可组合（`match=all|any`）+ 排序 + 分页，返回命中原因。

    口径、默认值与「只用当日及之前数据」的约束见 `docs/pattern-screening.md`。
    `conditions` 逗号分隔：`above_ma5/above_ma10/above_ma20`、`volume_breakout`、
    `first_yin`、`pullback_to_ma`。空值排序字段恒排最后。
    """
    result = await ScreenPatterns(SqlPatternMarket(session)).execute(
        ScreenRequest(
            trade_date=trade_date,
            conditions=(conditions,),
            match=match,
            sort=sort,
            direction=direction,
            options=PatternOptions(
                vol_ratio=vol_ratio,
                vol_window=vol_window,
                high_window=high_window,
                pullback_days=pullback_days,
                pullback_ma=pullback_ma,
                min_limit_days=min_limit_days,
            ),
        )
    )
    payload = result.to_dict()
    if result.gap is None:
        payload["fact"] = page_fact(
            payload["fact"], key="items", page=page, page_size=page_size
        )
    return api_ok(payload)
