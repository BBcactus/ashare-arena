"""analysis 域 REST：龙头候选池 + 形态筛选 + 结构化选股（只读）。

`/api/v1/analysis/candidates` 是打分结果的唯一出口：agent 研判、前端展示都读它，
不在这里重算（重算走 `RefreshCandidates` 用例，盘后由调度/手动触发）。

`/screen/*` 是选股引擎的 REST 出口；agent 侧 MCP 工具只转其中三个端点，
不直连数据库（见 docs/design/stock-screener-design.md §2.2）。
另有一个**盘中**读端点 `GET /screen/live`（S3，`docs/design/live-market-screen.md §5.4`），
只读 `screen_live_hit`，不对应 MCP 工具。
盘中实时全市场选股走 `POST /screen/query` / `/screen/explain` 的 DSL `live=true`
（`docs/design/live-market-screen.md` §6）：不读当日 `fact_indicator_daily`、
不写日线事实表，返回 `fact.live` 口径元数据；`screen_fields` 可查 `code` 过滤条件。
"""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Path, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.api.screen_deps import screen_query_for_request
from app.analysis.application.get_live_screen_hits import (
    DEFAULT_LIMIT,
    DEFAULT_PATTERN,
    MAX_LIMIT,
    GetLiveScreenHits,
)
from app.analysis.application.pattern_screen import (
    ScreenPatterns,
    ScreenRequest,
)
from app.analysis.application.run_intraday_replay import RunIntradayReplay
from app.analysis.application.run_screen_backtest import RunScreenBacktest
from app.analysis.application.scoring import (
    GetCandidateDetail,
    GetCandidates,
)
from app.analysis.application.screen_query import fields_catalog
from app.analysis.domain.patterns import PatternOptions
from app.analysis.infrastructure.intraday_replay_repository import SqlIntradayReplayMarket
from app.analysis.infrastructure.limit_up_history_repository import SqlLimitUpHistoryMarket
from app.analysis.infrastructure.live_screen_store import SqlLiveScreenStore
from app.analysis.infrastructure.pattern_repository import SqlPatternMarket
from app.analysis.infrastructure.repository import SqlCandidateRepository
from app.analysis.infrastructure.screen_backtest_repository import SqlScreenBacktestMarket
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
_CategoryQuery = Annotated[
    str | None, Query(pattern="^(quote|flow|valuation|sector|profile)$")
]
_PhaseQuery = Annotated[str | None, Query(pattern="^(P0|P1|P2)$")]
_LivePatternQuery = Annotated[
    str,
    Query(description="盘中形态名，目前只有 box_breakout_20"),
]
_LiveLimitQuery = Annotated[int, Query(ge=1, le=MAX_LIMIT)]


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


@router.post("/screen/query")
async def screen_query(
    request: Request,
    session: _SessionDep,
    query: Annotated[
        dict[str, Any],
        Body(description="结构化选股 DSL，见 screen_fields；live=true 走盘中实时口径"),
    ],
):
    """结构化选股：全市场横截面按条件过滤，返回分页后的个股列表。

    body 就是 DSL 本身：`where`（and/or/not + field/op/value）、`order_by`、
    `group_by`、`limit/offset`、`include`、`live`。字段清单走 `GET /screen/fields`；
    字段为 null 时任何条件都不命中，会记进 `items[].missing`。
    `live=true` 只在连续竞价时段可用：实时快照现算价量/P1/板块涨幅，返回 `fact.live`
    （as_of、覆盖、口径与 gaps），不写日线事实表；`code` 可作为普通条件过滤。
    """
    result = await screen_query_for_request(request, session).execute(query)
    return api_ok(result.to_dict())


@router.post("/screen/backtest")
async def screen_backtest(
    session: _SessionDep,
    query: Annotated[
        dict[str, Any],
        Body(description="选股回测请求：日期区间 + 选股条件 DSL + 前向周期，见 docs/screen-backtest.md"),
    ],
):
    """选股回测：条件 + 日期区间 → 逐信号日命中 → T+N 前向收益 → 情绪分层统计。

    只读用例：不写表、不下单；`where/include/order_by` 复用 `screen_query` 的 DSL
    （支持物理列 + 物化指标 + 截面排名字段 + 龙虎榜聚合 + 板块聚合 +
    limit_up_seal_60d；box_days_* 的 amp_cap 覆写按信号日现算）；前向收益 = T+1 开盘入场 / T+N 收盘出场，缺数据/停牌/
    涨跌停无法成交按状态计入 `excluded`（不当 0）。口径见 `docs/screen-backtest.md`。
    """
    result = await RunScreenBacktest(
        SqlScreenBacktestMarket(session),
        limit_up_history=SqlLimitUpHistoryMarket(session),
    ).execute(query)
    return api_ok(result.to_dict())


@router.post("/intraday-replay")
async def intraday_replay(
    session: _SessionDep,
    query: Annotated[
        dict[str, Any],
        Body(
            description=(
                "盘中回放/日内回测请求：日期区间 + 策略（screen/playbook/declarative）"
                " + 执行配置，见 docs/intraday-replay-backtest.md"
            )
        ),
    ],
):
    """盘中回放/日内回测：按事件时间推进 3 秒 tick+五档，同口径拒单/撮合/费用/账本。

    只读用例：不写表、不下单、不改现有交易规则；缺数据/停牌/无盘口/过期显式 gap。
    """
    result = await RunIntradayReplay(
        SqlIntradayReplayMarket(session),
        screen_market=SqlScreenBacktestMarket(session),
    ).execute(query)
    return api_ok(result.to_dict())


@router.post("/screen/explain")
async def screen_explain(
    request: Request,
    session: _SessionDep,
    query: Annotated[dict[str, Any], Body(description="与 screen_query 同一份 DSL")],
):
    """解释一次选股：逐条件通过数、差一条的 near_miss、可放宽的提示。

    不返回个股列表（要列表用 `screen_query`），用于 agent 自查条件是否写得太严；
    `live=true` 同样走盘中实时口径并附带 `fact.live`。
    """
    result = await screen_query_for_request(request, session).explain(query)
    return api_ok(result.to_dict())


@router.get("/screen/fields")
async def screen_fields(
    category: _CategoryQuery = None,
    phase: _PhaseQuery = None,
):
    """字段目录：每个字段的类型/单位/可用算子/空值语义/数据来源。

    构造查询前先读它，不要凭记忆猜字段名；`ratio` 一律小数（0.05 = 5%）。
    """
    result = fields_catalog(category=category, phase=phase)
    return api_ok(result.to_dict())


@router.get("/screen/live")
async def screen_live(
    session: _SessionDep,
    trade_date: _DateQuery = None,
    pattern: _LivePatternQuery = DEFAULT_PATTERN,
    limit: _LiveLimitQuery = DEFAULT_LIMIT,
):
    """今日盘中箱体突破命中（S2 扫描落库的实时快照，非盘后定格）。

    `trade_date` 缺省取该形态最近一个扫描日（非交易日 / 盘中首拍前回退上一扫描日）。
    `hits[]` 是命中行的最近一拍快照；`coverage` 是那拍扫描的覆盖率（缺口计数，
    不是命中数），拿不到时为 `null`，不当 0。口径见 `docs/pattern-screening.md`
    的「盘中 vs 盘后」一节。
    """
    result = await GetLiveScreenHits(SqlLiveScreenStore(session)).execute(
        trade_date=trade_date,
        pattern=pattern,
        limit=limit,
    )
    return api_ok(result.to_dict())
