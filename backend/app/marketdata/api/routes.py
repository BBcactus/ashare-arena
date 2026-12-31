"""marketdata REST 接口（`/api/v1/market/*`）。

只做协议层：取参数 → 调用用例 → `{code,message,data}` 包裹。
数据缺失写在 `data.gap` 里，HTTP 仍是 200（agent/前端按 gap 判断，不当 0）。
"""
from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.identity.api.deps import AgentIdentityDep, ReadAgentIdentityDep
from app.marketdata.application.read_quote_stream import ReadQuoteStream
from app.marketdata.application.stream_subscriptions import (
    ListQuoteStreamSubscriptions,
    SubscribeQuoteStream,
    UnsubscribeQuoteStream,
)
from app.marketdata.domain.quote_stream_subscription import (
    StreamSubscriptionLimits,
    StreamSubscriptionRegistryPort,
)
from app.marketdata.infrastructure.container import MarketDataContainer
from app.marketdata.infrastructure.quote_stream_scope import (
    SqlAgentStreamScope,
    SubscribedAgentStreamScope,
)
from app.marketdata.infrastructure.stream_config import build_subscription_limits
from app.marketdata.infrastructure.stream_subscriptions import (
    InMemoryStreamSubscriptionRegistry,
)
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.pagination import MAX_PAGE_SIZE, attach_pagination, page_fact
from app.shared.kernel.query import TradeDateParam, reject_unknown_query_params
from app.shared.kernel.result import ToolResult

router = APIRouter(
    prefix="/api/v1/market",
    tags=["market"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，agent 会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

PeriodQuery = Annotated[str, Query(pattern="^(1d|1w|1m)$")]
CountQuery = Annotated[int, Query(ge=1, le=20000)]
AdjustQuery = Annotated[str, Query(pattern="^(qfq|hfq|none)$")]
#: 交易日参数：同时收 `trade_date`（规范名）与 `date`（历史别名），见 shared/kernel/query.py。
DateQuery = TradeDateParam
RankingSortQuery = Annotated[
    str, Query(pattern="^(change_pct|volume|amount|turnover_rate)$")
]
RankingCountQuery = Annotated[int, Query(ge=1, le=500)]
PageQuery = Annotated[int, Query(ge=1)]
PageSizeQuery = Annotated[int, Query(ge=1, le=200)]
RankingDirectionQuery = Annotated[str, Query(pattern="^(asc|desc)$")]
LimitUpDatesQuery = Annotated[int, Query(ge=1, le=365)]
#: 相对强度回看窗口（交易日）：1..250，常用 20 / 60 两档。
RsWindowQuery = Annotated[int, Query(ge=1, le=250)]
#: 相对强度基准：所属行业板块等权，或某个指数（代码同 index_kline）。
BenchmarkQuery = Annotated[
    str, Query(pattern="^(sector|hs300|sh|sz|cyb|kc50|bj50)$")
]
#: 外盘日线根数：默认 1（只要最新收盘），上限 520（日线图要 250 根 + 余量）。
OverseasCountQuery = Annotated[int, Query(ge=1, le=520)]
#: 指数分组：`all` = 全部四个分区；其余与 `domain/index_catalog.GROUPS` 一致。
IndexGroupQuery = Annotated[str, Query(pattern="^(all|cn|hk|global|futures_fx)$")]
#: 指数分时粒度：1 分钟（当天）/ 5 分钟（近 21 个交易日）。
IndexGranularityQuery = Annotated[str, Query(pattern="^(1|5)$")]
#: 指数分时根数上限：1 分钟 240 根 / 5 分钟 1000 根，交给用例与上游卡。
IndexCountQuery = Annotated[int, Query(ge=1, le=1000)]
#: 涨速窗口（秒）：与 application/get_speed.py 的上下限保持一致。
WindowQuery = Annotated[int, Query(ge=30, le=600)]
#: 个股微观结构样本窗（秒）：与 domain/market_temperature.py 的 MICRO_MIN/MAX 一致。
StockTempWindowQuery = Annotated[int, Query(ge=30, le=900)]
#: 竞价过程时段边界：HH:MM 或 HH:MM:SS；时分秒范围由用例 `time.fromisoformat` 校验。
ClockQuery = Annotated[str, Query(pattern=r"^\d{1,2}:\d{2}(:\d{2})?$")]


def _container(request: Request) -> MarketDataContainer:
    container = getattr(request.app.state, "marketdata", None)
    if container is None or container.get_quote is None:
        raise RuntimeError("marketdata 容器尚未启动")
    return container


@router.get("/stock/{code}/profile")
async def get_stock_profile(code: str, request: Request):
    result = await _container(request).get_stock_profile.execute(code)
    return api_ok(result.to_dict())


@router.get("/quote/{code}")
async def get_quote(code: str, request: Request):
    result = await _container(request).get_quote.execute(code)
    return api_ok(result.to_dict())


@router.get("/quotes")
async def get_quotes(request: Request, codes: str = Query(..., max_length=800)):
    """批量行情（自选/持仓补价）：`codes=600000,000001`，一次最多 50 只。"""
    result = await _container(request).get_quotes.execute(codes.split(","))
    return api_ok(result.to_dict())


@router.get("/session")
async def get_market_session(request: Request):
    """当前市场时段（顶栏休市标识 / agent 时间语境）。

    `fact`：`now_text`（北京时间 `YYYY-MM-DD HH:MM:SS`）、`session_label`
    （盘前/集合竞价/早盘/午休/午盘/收盘集合竞价/盘后/休市，节假日为「国庆休市」这类）、
    `is_trading_day`、`holiday`（节日名，周末为 null）、`phase`（trading/domain/session
    的阶段名，休市日为 `closed`）、`can_place` / `can_cancel`（此刻下单/撤单是否放行，
    取 `order_window`，休市日恒 false）。休市表是预估年份时
    `gap=trading_calendar.estimated`，HTTP 仍 200。
    """
    result = await _container(request).get_market_session.execute()
    return api_ok(result.to_dict())


@router.get("/calendar")
async def get_trading_calendar(
    request: Request,
    trade_date: DateQuery = None,
    start: date | None = None,
    end: date | None = None,
):
    """交易日历：某日是否交易日 / 区间内的开市与休市安排。

    `trade_date`（`date` 是历史别名）查单日，可为未来日期；`start`/`end` 查区间
    （含两端，最多 62 天）；都不传=今天。`trade_date` 与 `start`/`end` 不能同时传。
    `fact.days[]` 逐日给 `is_trading_day`/`estimated`/`holiday`；单日查询另有顶层
    `date`/`is_trading_day`/`holiday`/`estimated`。休市表是预估年份时
    `gap=trading_calendar.estimated`，HTTP 仍 200。
    """
    result = await _container(request).get_trading_calendar.execute(
        trade_date=trade_date, start=start, end=end
    )
    return api_ok(result.to_dict())


@router.get("/depth/{code}")
async def get_depth(code: str, request: Request):
    result = await _container(request).get_depth.execute(code)
    return api_ok(result.to_dict())


@router.get("/kline/{code}")
async def get_kline(
    code: str,
    request: Request,
    period: PeriodQuery = "1d",
    count: CountQuery = 100,
    adjust: AdjustQuery = "qfq",
    full_history: bool = False,
):
    result = await _container(request).get_kline.execute(
        code, period=period, count=count, adjust=adjust,
        **({"full_history": True} if full_history else {}),
    )
    return api_ok(result.to_dict())


@router.get("/minute/{code}")
async def get_minute(code: str, request: Request, trade_date: DateQuery = None):
    """个股分时：当日实时（1 分钟线），历史读 `kline_minute`（5 分钟线）。"""
    result = await _container(request).get_minute.execute(code, trade_date=trade_date)
    return api_ok(result.to_dict())


@router.get("/speed/{code}")
async def get_speed(code: str, request: Request, window_seconds: WindowQuery = 60):
    """个股涨速：`P_t / P_{t-window} - 1`，用 1 分钟线本地算，不落库。

    返回里的 `speed_pct` 是比例（0.0123 = +1.23%）；`window_seconds` 是实际跨度，
    停牌/午休造成缺口时会大于请求值。
    """
    result = await _container(request).get_speed.execute(code, window_seconds=window_seconds)
    return api_ok(result.to_dict())


@router.get("/sector-speed/{code}")
async def get_sector_speed(code: str, request: Request, window_seconds: WindowQuery = 120):
    """板块涨速：成分股涨跌幅均值（算术平均）在 `window` 内的变化。

    数据来自本地 `sector_flow_tick`（盘中约每 2 分钟一拍），实时算、不落库；
    `code` 是板块代码 `BKxxxx`，不是个股代码。
    """
    result = await _container(request).get_sector_speed.execute(
        code, window_seconds=window_seconds
    )
    return api_ok(result.to_dict())


@router.get("/indexes")
async def list_indexes(request: Request, group: IndexGroupQuery = "all"):
    """全部指数分区列表（一次窗口查询取每个 key 最新两根）。

    `group=all|cn|hk|global|futures_fx`；缺数据的标的照常返回、`available=false`，
    缺口写进 `gap`（HTTP 200）。行情页的「大盘 + 外盘一张卡」与「全部行情」都用它。
    """
    result = await _container(request).list_indexes.execute(group)
    return api_ok(result.to_dict())


@router.get("/index/{index}/minute")
async def get_index_minute(
    index: str,
    request: Request,
    trade_date: DateQuery = None,
    granularity: IndexGranularityQuery = "1",
    count: IndexCountQuery | None = None,
):
    """国内指数分时：`granularity=1` 当天 1 分钟，`=5` 近 21 个交易日 5 分钟。

    外盘/港股/期货只提供日线，请求分时返回 200 + gap。分时只读上游、不落库。
    """
    result = await _container(request).get_index_minute.execute(
        index, trade_date=trade_date, granularity=int(granularity), count=count
    )
    return api_ok(result.to_dict())


@router.get("/index/{index}/kline")
async def get_index_kline(
    index: str,
    request: Request,
    period: PeriodQuery = "1d",
    count: CountQuery = 100,
    full_history: bool = False,
):
    result = await _container(request).get_index_kline.execute(
        index, period=period, count=count,
        **({"full_history": True} if full_history else {}),
    )
    return api_ok(result.to_dict())


@router.get("/limit-up-pool")
async def get_limit_up_pool(
    request: Request,
    trade_date: DateQuery = None,
    page: PageQuery = 1,
    # 涨跌停/炸板池是交易敏感数据：默认取全（单日常态 <200 只），
    # MCP 不传分页时也不会只看到前 50 只；超过 200 只时响应里 truncated=true。
    page_size: PageSizeQuery = MAX_PAGE_SIZE,
):
    result = await _container(request).get_zt_pool.execute(trade_date)
    fact = result.to_dict()
    if fact.get("fact"):
        fact["fact"] = page_fact(fact["fact"], key="stocks", page=page, page_size=page_size)
    return api_ok(fact)


@router.get("/limit-up-ladder")
async def get_limit_up_ladder(request: Request, trade_date: DateQuery = None):
    result = await _container(request).get_limit_up_ladder.execute(trade_date)
    return api_ok(result.to_dict())


@router.get("/limit-up/dates")
async def get_limit_up_dates(request: Request, limit: LimitUpDatesQuery = 90):
    """可用交易日（倒序，最新在前）：涨停页日期切换器用。

    `limit` 是日期条长度（旧前端语义），不是分页页大小；`total` 是「情绪 + 涨停池
    都有数据」的全部交易日数，`complete=true` 表示这条日期条没有截断。
    """
    result = await _container(request).get_limit_up_dates.execute(limit=limit)
    payload = result.to_dict()
    if payload.get("fact"):
        total = payload["fact"].get("total")
        payload["fact"] = attach_pagination(
            payload["fact"],
            key="dates",
            page=1,
            # 日期条没有页码：页大小取 min(limit, total)，避免 total 比一页还小时
            # 出现 page_size=90 / 本页 27 条 的自相矛盾。
            page_size=min(limit, total) if total else limit,
            total=total,
        )
    return api_ok(payload)


@router.get("/emotion")
async def get_emotion(request: Request, trade_date: DateQuery = None):
    """盘面情绪：涨停/炸板/跌停家数、连板天梯、六项指标、天气卡、一句话结论。"""
    result = await _container(request).get_emotion.execute(trade_date=trade_date)
    return api_ok(result.to_dict())


@router.get("/limit-down-pool")
async def get_limit_down_pool(
    request: Request,
    trade_date: DateQuery = None,
    page: PageQuery = 1,
    page_size: PageSizeQuery = MAX_PAGE_SIZE,
):
    result = await _container(request).get_dt_pool.execute(trade_date)
    fact = result.to_dict()
    if fact.get("fact"):
        fact["fact"] = page_fact(fact["fact"], key="stocks", page=page, page_size=page_size)
    return api_ok(fact)


@router.get("/broken-board-pool")
async def get_broken_board_pool(
    request: Request,
    trade_date: DateQuery = None,
    page: PageQuery = 1,
    page_size: PageSizeQuery = MAX_PAGE_SIZE,
):
    result = await _container(request).get_zb_pool.execute(trade_date)
    fact = result.to_dict()
    if fact.get("fact"):
        fact["fact"] = page_fact(fact["fact"], key="stocks", page=page, page_size=page_size)
    return api_ok(fact)


@router.get("/sprint-pool")
async def get_sprint_pool(
    request: Request,
    page: PageQuery = 1,
    page_size: PageSizeQuery = MAX_PAGE_SIZE,
):
    """强势股池：上游单日最多 300，真库当日 56（2026-11-23）；默认 200 一页即可取全。"""
    result = await _container(request).get_sprint_pool.execute()
    payload = result.to_dict()
    if payload.get("fact"):
        payload["fact"] = page_fact(
            payload["fact"], key="stocks", page=page, page_size=page_size
        )
    return api_ok(payload)


@router.get("/zt-reasons")
async def get_zt_reasons(request: Request, date: DateQuery = None):
    result = await _container(request).get_zt_reasons.execute(date)
    return api_ok(result.to_dict())


@router.get("/dragon-tiger")
async def get_dragon_tiger(
    request: Request,
    trade_date: DateQuery = None,
    page: PageQuery = 1,
    # 默认取全：MCP `dragon_tiger_get` 没有分页参数，默认 50 会让 agent 只看到半张榜；
    # 龙虎榜单日 ≤200 条，正好是 MAX_PAGE_SIZE。前端仍显式传 page_size=50 分页浏览。
    page_size: PageSizeQuery = MAX_PAGE_SIZE,
):
    result = await _container(request).get_dragon_tiger.execute(trade_date)
    fact = result.to_dict()
    if fact.get("fact"):
        # 用例返回的列表键是 `rows`（MCP 契约叫 `items`）：键名对不上曾让 items 恒空、
        # total 恒 0，见 shared/kernel/pagination.py 的说明。
        fact["fact"] = page_fact(fact["fact"], key="rows", page=page, page_size=page_size)
    return api_ok(fact)


@router.get("/dragon-tiger/detail")
async def get_dragon_tiger_detail(request: Request, trade_date: DateQuery = None):
    result = await _container(request).get_lhb_detail.execute(trade_date)
    return api_ok(result.to_dict())


# 龙虎榜页专用别名：/lhb/* 与 /dragon-tiger/* 同源，前端按页面语义取用
@router.get("/lhb/detail")
async def get_lhb_detail(request: Request, trade_date: DateQuery = None):
    result = await _container(request).get_lhb_detail.execute(trade_date)
    return api_ok(result.to_dict())


@router.get("/lhb/dates")
async def get_lhb_dates(
    request: Request,
    limit: int | None = None,
    page: PageQuery = 1,
    page_size: PageSizeQuery | None = None,
):
    """龙虎榜日期条：`limit`（旧前端）等价于首页 `page_size`；total 是全部交易日数。"""
    result = await _container(request).get_lhb_dates.execute()
    payload = result.to_dict()
    if payload.get("fact"):
        payload["fact"] = page_fact(
            payload["fact"],
            key="dates",
            page=page,
            page_size=page_size or limit or MAX_PAGE_SIZE,
        )
    return api_ok(payload)


@router.get("/lhb/seats")
async def get_lhb_seats(
    request: Request,
    limit: int | None = None,
    page: PageQuery = 1,
    page_size: PageSizeQuery | None = None,
):
    """活跃席位画像：默认一次取全（184 条），`limit` 旧参数等价于首页页大小。"""
    result = await _container(request).get_lhb_seats.execute()
    payload = result.to_dict()
    if payload.get("fact"):
        payload["fact"] = page_fact(
            payload["fact"],
            key="seats",
            page=page,
            page_size=page_size or limit or MAX_PAGE_SIZE,
        )
    return api_ok(payload)


@router.get("/lhb/profiles")
async def get_lhb_profiles(
    request: Request,
    limit: int | None = None,
    alias_type: str | None = None,
    page: PageQuery = 1,
    page_size: PageSizeQuery | None = None,
):
    result = await _container(request).get_lhb_profiles.execute(alias_type=alias_type)
    payload = result.to_dict()
    if payload.get("fact"):
        payload["fact"] = page_fact(
            payload["fact"],
            key="profiles",
            page=page,
            page_size=page_size or limit or MAX_PAGE_SIZE,
        )
    return api_ok(payload)


@router.get("/sector-flow")
async def get_sector_flow(
    request: Request,
    kind: str = "industry",
    page: PageQuery = 1,
    page_size: PageSizeQuery = 50,
):
    result = await _container(request).get_sector_flow.execute(kind)
    fact = result.to_dict()
    if fact.get("fact"):
        fact["fact"] = page_fact(fact["fact"], key="sectors", page=page, page_size=page_size)
    return api_ok(fact)


@router.get("/sector-board")
async def sector_board(
    request: Request,
    kind: str = "industry",
    q: str | None = None,
    page: int = 1,
    page_size: int = 50,
    sort: str = "share",
) -> dict:
    """板块榜（本地库）：成交额占比 + 水位 + 分位；sort=share/change/zt。

    用例返回该 kind 全量，分页只在这里做；`total` 是板块总数。
    旧 `limit` 参数已移除（它只切到 600，单 kind 从未触顶，却让 total 变成截断后的条数）。
    """
    container = _container(request)
    result = await container.get_sector_board.execute(kind=kind, q=q, sort=sort)
    payload = result.to_dict()
    if payload.get("fact"):
        payload["fact"] = page_fact(
            payload["fact"], key="boards", page=page, page_size=page_size
        )
    return api_ok(payload)


@router.get("/sector-pool")
async def sector_pool(request: Request, kind: str = "industry", limit: int = 10) -> dict:
    """板块资金池（本地库）：最新资金流日的主力净流入/净流出榜。"""
    container = _container(request)
    result = await container.get_sector_pool.execute(kind=kind, limit=limit)
    return api_ok(result.to_dict())


@router.get("/sector/{sector_code}/profile")
async def sector_profile(
    request: Request, sector_code: str, days: int = 60
) -> dict:
    """板块详情（本地库）：概况 + 近 N 日占比/资金曲线 + 成分股。"""
    container = _container(request)
    result = await container.get_sector_profile.execute(sector_code, days=days)
    return api_ok(result.to_dict())


@router.get("/sector/{sector_code}/members")
async def get_sector_members(
    sector_code: str,
    request: Request,
    kind: str | None = Query(None, description="只校验不筛选：industry/concept，对不上 422"),
    page: PageQuery = 1,
    page_size: PageSizeQuery = MAX_PAGE_SIZE,
):
    """板块成分股（本地库）：成分 + 每只股票最新一根日线；行内口径与缺口见 `gap_fields`。"""
    result = await _container(request).get_sector_members.execute(sector_code, kind=kind)
    payload = result.to_dict()
    fact = payload.get("fact")
    if fact:
        payload["fact"] = page_fact(fact, key="members", page=page, page_size=page_size)
    return api_ok(payload)


@router.get("/sector/{sector_code}/flow-history")
async def get_sector_flow_history(sector_code: str, request: Request, days: int = 90):
    result = await _container(request).get_sector_flow_history.execute(sector_code, days)
    return api_ok(result.to_dict())


@router.get("/ranking")
async def get_ranking(
    request: Request,
    sort: RankingSortQuery = "change_pct",
    direction: RankingDirectionQuery = "desc",
    page: PageQuery = 1,
    page_size: PageSizeQuery = 20,
    count: int | None = Query(None, ge=1, le=500, deprecated=True),
):
    """全市场排行：服务端分页（`pagination.total` 取上游 A 股总数）。"""
    kwargs: dict = {"sort": sort, "direction": direction}
    if count is not None:
        kwargs["count"] = count
    else:
        kwargs.update(page=page, page_size=page_size)
    result = await _container(request).get_ranking.execute(**kwargs)
    payload = result.to_dict()
    fact = payload.get("fact")
    if fact:
        payload["fact"] = attach_pagination(
            fact,
            key="items",
            page=1 if count is not None else page,
            page_size=count if count is not None else page_size,
            total=fact.get("total"),
        )
    return api_ok(payload)


@router.get("/relative-strength-ranking")
async def get_relative_strength_ranking(
    request: Request,
    window: RsWindowQuery = 20,
    benchmark: BenchmarkQuery = "hs300",
    sector: str | None = Query(None, description="限定板块（如 BK0475）；给了就用该板块等权作基准"),
    direction: RankingDirectionQuery = "desc",
    page: PageQuery = 1,
    page_size: PageSizeQuery = 50,
):
    """个股相对强度榜：全市场或指定板块，RS 降序（可 asc），服务端分页。"""
    result = await _container(request).get_relative_strength_ranking.execute(
        window=window, benchmark=benchmark, sector=sector, direction=direction
    )
    payload = result.to_dict()
    fact = payload.get("fact")
    if fact:
        payload["fact"] = page_fact(fact, key="items", page=page, page_size=page_size)
    return api_ok(payload)


@router.get("/relative-strength/{code}")
async def get_relative_strength(
    request: Request,
    code: str,
    window: RsWindowQuery = 20,
    benchmark: BenchmarkQuery = "hs300",
    sector: str | None = Query(None, description="指名基准板块：个股必须属于该板块，否则 422"),
):
    """单只个股相对强度：RS / 分位 / 位次 + 基准与窗口。

    注意路由顺序：榜单 `/relative-strength-ranking` 必须定义在这个动态段之前。
    """
    result = await _container(request).get_relative_strength.execute(
        code, window=window, benchmark=benchmark, sector=sector
    )
    return api_ok(result.to_dict())


@router.get("/board-history")
async def get_board_history(request: Request, days: int = 30):
    """盘面历史：情绪趋势 / 两融北向 / 题材榜 / 外盘 / 龙虎榜资金面（本地库）。"""
    result = await _container(request).get_board_history.execute(days=days)
    return api_ok(result.to_dict())


# ------------------------------------------------------------------ 动态分析（本地库）

KindQuery = Annotated[str, Query(pattern="^(industry|concept)$")]


@router.get("/sector-trend-matrix")
async def get_sector_trend_matrix(
    request: Request,
    kind: KindQuery = "concept",
    days: int = Query(20, ge=5, le=60),
    board_codes: str | None = Query(
        None, description="逗号分隔的板块代码（最多 60 个）；不传=该 kind 全板块"
    ),
    include_series: bool = Query(False, description="是否附带逐日序列（对齐 dates）"),
    limit: int = Query(50, ge=1, le=600, description="按 sort 排序后返回前 N 个（默认 50）"),
    sort: str = Query(
        "change_pct",
        pattern="^(change_pct|main_net|main_net_5d|main_net_20d|ret_5d|ret_20d|zt_count|zt_sum_5d|board_code)$",
        description="排序字段，默认 change_pct",
    ),
    order: str = Query("desc", pattern="^(asc|desc)$", description="升序/降序，默认 desc"),
):
    """全板块多日趋势矩阵：最新快照 + 多日收益/均线/资金/涨停家数 + 领涨股。"""
    result = await _container(request).get_sector_trend_matrix.execute(
        kind=kind,
        days=days,
        board_codes=board_codes,
        include_series=include_series,
        limit=limit,
        sort=sort,
        order=order,
    )
    return api_ok(result.to_dict())


@router.get("/sector-rotation")
async def get_sector_rotation(
    request: Request,
    kind: KindQuery = "concept",
    trade_date: DateQuery = None,
    snapshots: int = Query(60, ge=1, le=121),
    window_minutes: int = Query(5, ge=1, le=60),
    board_codes: str | None = Query(
        None, description="逗号分隔的板块代码；不传=全部板块"
    ),
    include_series: bool = Query(False, description="是否附带逐拍序列"),
    limit: int = Query(50, ge=1, le=600, description="返回最新横截面排名前 N 个"),
):
    """盘中板块轮动序列：全板块横截面涨速/排名变化/资金流变化（本地 tick 聚合）。"""
    result = await _container(request).get_sector_rotation.execute(
        kind=kind,
        trade_date=trade_date,
        snapshots=snapshots,
        window_minutes=window_minutes,
        board_codes=board_codes,
        include_series=include_series,
        limit=limit,
    )
    return api_ok(result.to_dict())


@router.get("/theme-validation")
async def get_theme_validation(
    request: Request,
    days: int = Query(5, ge=1, le=30),
    limit: int = Query(20, ge=1, le=100),
    theme: str | None = Query(None, description="题材名子串过滤（大小写不敏感）"),
):
    """题材聚类历史 + 次日验证（溢价/晋级率/炸板率 + 全市场基线）。"""
    result = await _container(request).get_theme_validation.execute(
        days=days,
        limit=limit,
        theme_filter=theme,
    )
    return api_ok(result.to_dict())


@router.get("/forward-returns")
async def get_forward_returns(
    request: Request,
    codes: str = Query(..., description="逗号分隔的股票代码或板块代码（最多 50 个）"),
    asset: str = Query("stock", pattern="^(stock|sector)$"),
    start_date: date | None = Query(None, description="信号起始日（含）"),
    end_date: date | None = Query(None, description="信号截止日（含，默认今天）"),
    horizons: str = Query("1,3,5", description="逗号分隔的前向交易日数（1–20）"),
    days: int = Query(10, ge=1, le=60, description="未给 start_date 时取最近 N 个交易日"),
):
    """前向收益导出：给定代码/板块与信号日期区间，导出 T+N 收益与汇总。"""
    result = await _container(request).get_forward_returns.execute(
        codes=codes,
        asset=asset,
        start_date=start_date,
        end_date=end_date,
        horizons=horizons,
        days=days,
    )
    return api_ok(result.to_dict())


@router.get("/search")
async def search_market(
    request: Request,
    q: str,
    limit: int = 20,
    kind: str | None = None,
):
    """个股 + 板块的模糊搜索（代码/名称/全拼/首字母，如 yhdz → 银河电子）。"""
    result = await _container(request).search_market.execute(q, limit=limit, kind=kind)
    return api_ok(result.to_dict())


@router.get("/resolve")
async def resolve_code(request: Request, q: str, limit: int = Query(5, ge=1, le=20)):
    """名称/拼音/代码 → 候选代码（多命中全给，不猜）。

    agent 拿到的常是「东晶电子」而不是 002199，用它换成代码再调行情/下单工具。
    `resolved` 只有在精确命中或唯一候选时才非空；`ambiguous=true` 时自己按板块/涨幅判断。
    """
    result = await _container(request).resolve_code.execute(q, limit=limit)
    return api_ok(result.to_dict())


@router.get("/index-snapshot")
async def get_index_snapshot(request: Request):
    """6 个 A 股指数最新点位 + 10 个外盘指数（顶栏指数带与首页卡片共用）。"""
    result = await _container(request).get_index_snapshot.execute()
    return api_ok(result.to_dict())


@router.get("/overseas")
async def get_overseas(
    request: Request,
    symbols: str | None = Query(
        None, description="逗号分隔，如 100.NDX,HSI,道指；缺省返回全部已配置外盘指数"
    ),
    count: OverseasCountQuery = 1,
):
    """外盘指数日线（**收盘级**，只读库 `overseas_kline`）。

    每个标的：symbol/name/trade_date/close/pct_chg(ratio)/prev_close/as_of/is_final/
    stale/synced_at/source。没同步过的标的字段给 null，原因写进 `fact.gaps`，HTTP 仍 200。
    """
    result = await _container(request).get_overseas.execute(symbols, count=count)
    return api_ok(result.to_dict())


@router.get("/seal-snapshot")
async def get_seal_snapshot(request: Request):
    """封单走势：当日各时点封单家数/总额/平均封单比（本地库）。"""
    result = await _container(request).get_seal_day.execute()
    return api_ok(result.to_dict())


@router.get("/seal-snapshot/{code}")
async def get_seal_series(
    code: str,
    request: Request,
    trade_date: DateQuery = None,
    days: int = Query(5, ge=1, le=20),
):
    """单票封单时序（打板细节）：按交易日 × 5 个时点看封单额/封单比/炸板次数。

    数据来自 `seal_snapshot`（10:00/11:00/13:30/14:30/15:00 五个时点）；没进过涨停池的票
    没有记录，返回空 + `gap`，不当 0。给 `trade_date` 只看那一天，不给则取最近 `days` 个有记录的交易日。
    """
    result = await _container(request).get_seal_series.execute(
        code, trade_date=trade_date, days=days
    )
    return api_ok(result.to_dict())


@router.get("/sector-water")
async def get_sector_water(request: Request, kind: str = "industry", limit: int = 8):
    """板块水位：成交额占比与相对 5 日均值的水位（本地库）。"""
    result = await _container(request).get_sector_water.execute(kind=kind, limit=limit)
    return api_ok(result.to_dict())


@router.get("/news")
async def get_news(
    request: Request,
    q: str | None = None,
    source: str | None = None,
    topic: str | None = None,
    days: int = 0,
    date: DateQuery = None,
    limit: int = 30,
    page: PageQuery = 1,
    page_size: int | None = None,
):
    """资讯流（本地库）：模糊搜索 + 来源 + 题材 + 日期范围 + 去重后分页。

    `page_size` 省略时沿用 `limit` 当页大小，保持旧调用 `?limit=30` 的结果不变。
    """
    result = await _container(request).get_news.execute(
        limit=limit,
        source=source,
        q=q,
        topic=topic,
        days=days,
        date=date,
        page=page,
        page_size=page_size,
    )
    return api_ok(result.to_dict())


@router.get("/news/stats")
async def get_news_stats(
    request: Request,
    q: str | None = None,
    source: str | None = None,
    days: int = 0,
    date: DateQuery = None,
):
    """资讯原始统计（不去重，库中真实条数）：总数 / 分源 / 分天 / 题材榜。

    `source` 只收窄题材榜（切媒体时题材分布跟着变）；总数 / 分源 / 分天始终全量口径，
    不因 `source` 归零。
    """
    result = await _container(request).get_news_stats.execute(
        q=q, source=source, days=days, date=date
    )
    return api_ok(result.to_dict())


@router.get("/auction-board")
async def get_auction_board(
    request: Request,
    trade_date: DateQuery = None,
    limit: int = 6000,
    order: str = "amount",
    filter: str = "all",
    q: str | None = None,
    page: PageQuery = 1,
    page_size: PageSizeQuery = 100,
):
    """集合竞价全表 + 强弱分布（排序/筛选/搜索后统一分页）。"""
    result = await _container(request).get_auction_board.execute(
        trade_date=trade_date, limit=limit, order=order, filter=filter, q=q
    )
    fact = result.to_dict()
    if fact.get("fact"):
        fact["fact"] = page_fact(fact["fact"], key="rows", page=page, page_size=page_size)
    return api_ok(fact)


@router.get("/auction")
async def get_auction(
    request: Request,
    trade_date: DateQuery = None,
    limit: int | None = None,
    page: PageQuery = 1,
    page_size: PageSizeQuery | None = None,
    code: Annotated[
        str | None, Query(min_length=6, max_length=12, description="单票代码；给了就只查该票")
    ] = None,
):
    """集合竞价榜：按竞价额倒序，`total` 是当日全市场条数（真库 5523）。

    `limit` 是旧前端传的「一页多少条」，等价于首页 `page_size`；翻页用 page。
    带 `code` 时返回单票（`rows` 一条）；数据来自本地 `auction_daily`，
    09:31 竞价窗口结束后照样能读当日已落库结果。
    """
    result = await _container(request).get_auction.execute(
        trade_date=trade_date,
        page=page,
        page_size=page_size or limit or 50,
        code=code,
    )
    return api_ok(result.to_dict())


@router.get("/auction/process")
async def get_auction_process(
    request: Request,
    code: Annotated[str, Query(min_length=1, max_length=12, description="单票代码，必填")],
    trade_date: DateQuery = None,
    start_time: ClockQuery | None = None,
    end_time: ClockQuery | None = None,
    limit: Annotated[int, Query(ge=1, le=600, description="帧数上限，默认 200")] = 200,
):
    """单票竞价过程帧（09:15–09:25 逐帧虚拟匹配）+ 现算摘要。

    与 `/auction`（09:25 定盘快照）分工：本接口看过程（价格跳变、撤单、量堆叠），
    数据来自本地 `auction_frame`；`unmatched_volume` 源端拿不到时为 null 并写 gap。
    """
    result = await _container(request).get_auction_process.execute(
        code,
        trade_date=trade_date,
        start_time=start_time,
        end_time=end_time,
        limit=limit,
    )
    return api_ok(result.to_dict())


@router.get("/stream")
async def get_market_stream(
    request: Request,
    identity: ReadAgentIdentityDep,
    codes: Annotated[
        str | None,
        Query(max_length=400, description="逗号分隔的 6 位股票代码（最多 20 只）"),
    ] = None,
    scope: Annotated[
        str | None,
        Query(description="codes（显式代码）| agent（本 agent 重点范围）| market（全局聚合）"),
    ] = None,
    window_seconds: Annotated[int, Query(ge=30, le=1800, description="回看窗口（秒）")] = 180,
    fields: Annotated[
        str | None,
        Query(description="逗号分隔：tick,book（默认两者）"),
    ] = None,
    raw: Annotated[bool, Query(description="true=原始短窗（≤30s、≤3 只），默认聚合")] = False,
    sample_seconds: Annotated[
        int | None,
        Query(ge=3, le=1800, description="显式采样步长（秒）；缺省自动（>300s 窗口 60s）"),
    ] = None,
):
    """只读行情流视图（M2）：进程内 3 秒 ring 的窗口聚合/原始短窗/全局入口。

    `codes` 显式给代码、`scope=agent` 读本 agent 持仓/在途委托/自选范围、`scope=market`
    只回聚合计数（不列其他 agent 范围里的代码）。窗口/数量/raw 超限会显式写 gap，
    缺失/陈旧/seq 跳号同样写 gap，不补 0。只读、不审计（纯读）。
    """
    ring = getattr(request.app.state, "quote_stream_ring", None)
    async with session_scope() as session:
        reader = ReadQuoteStream(
            ring,
            enabled=ring is not None,
            focus_scope=SubscribedAgentStreamScope(
                SqlAgentStreamScope(session), _subscription_registry(request)
            ),
        )
        result = await reader.execute(
            codes=codes,
            scope=scope,
            window_seconds=window_seconds,
            fields=fields,
            raw=raw,
            sample_seconds=sample_seconds,
            agent_id=identity.agent.id,
        )
    return api_ok(result.to_dict())


# ----------------------------------------------------------------- 行情流订阅（M3）
#
# 订阅是「服务端评估 / 拉取的门票」，不因订阅存在而每拍唤醒模型；命中仍走既有
# `market.watch_hit` 事件。租约表在进程内（重启即失效），按 agent 身份隔离。


def _subscription_registry(request: Request) -> StreamSubscriptionRegistryPort:
    registry = getattr(request.app.state, "quote_stream_subscriptions", None)
    if registry is None:
        registry = InMemoryStreamSubscriptionRegistry()
        request.app.state.quote_stream_subscriptions = registry
    return registry


def _subscription_limits() -> StreamSubscriptionLimits:
    return build_subscription_limits(get_settings())


def _subscribe_subject_id(result: ToolResult, raw_codes: str | list[str]) -> str:
    """订阅审计的 subject_id：优先取已登记的规范化代码（字符串输入不会按字符拆开）。"""
    subscriptions = (result.fact or {}).get("subscriptions") or []
    codes = [
        str(entry["code"])
        for entry in subscriptions
        if isinstance(entry, dict) and entry.get("code")
    ]
    if not codes:
        parts = (
            raw_codes
            if isinstance(raw_codes, list)
            else str(raw_codes).replace("，", ",").split(",")
        )
        codes = [str(part).strip() for part in parts if str(part).strip()]
    return ",".join(codes)[:64]


class StreamSubscribeBody(BaseModel):
    codes: str | list[str] = Field(
        ..., description="6 位股票代码（逗号分隔字符串或数组；单次最多 100 只）"
    )
    fields: str | list[str] | None = Field(
        None, description="tick,book（默认两者）"
    )
    ttl_seconds: int | None = Field(
        None, description="租约 TTL（秒）；缺省用配置默认值（300），越界显式 gap"
    )
    watch_item_id: int | None = Field(
        None, description="可选：只服务这条 watch_item 的订阅"
    )
    signal_kinds: str | list[str] | None = Field(
        None, description="可选：订阅的信号种类（缺省全部）"
    )


@router.post("/stream/subscriptions")
async def subscribe_market_stream(
    body: StreamSubscribeBody,
    request: Request,
    identity: AgentIdentityDep,
):
    """订阅（或续期/更新）行情流租约：幂等，按 agent 隔离，配额/TTL/代码越界显式 gap。"""
    result = await SubscribeQuoteStream(
        _subscription_registry(request), limits=_subscription_limits()
    ).execute(
        agent_id=identity.agent.id,
        codes=body.codes,
        fields=body.fields,
        ttl_seconds=body.ttl_seconds,
        watch_item_id=body.watch_item_id,
        signal_kinds=body.signal_kinds,
    )
    async with session_scope() as session:
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="stream.subscribe",
                subject_type="stream_subscription",
                subject_id=_subscribe_subject_id(result, body.codes),
                result="rejected" if result.gap else "success",
                detail={
                    "gap": result.gap,
                    "created": (result.fact or {}).get("created"),
                    "updated": (result.fact or {}).get("updated"),
                },
            ),
        )
        await session.commit()
    return api_ok(result.to_dict())


@router.get("/stream/subscriptions")
async def list_market_stream_subscriptions(request: Request, identity: ReadAgentIdentityDep):
    """列出本 agent 当前活跃租约（只读、不审计；过期条目会被清理并记 gap）。"""
    result = await ListQuoteStreamSubscriptions(
        _subscription_registry(request), limits=_subscription_limits()
    ).execute(agent_id=identity.agent.id)
    return api_ok(result.to_dict())


@router.delete("/stream/subscriptions")
async def unsubscribe_market_stream(
    request: Request,
    identity: AgentIdentityDep,
    codes: Annotated[
        str | None,
        Query(max_length=400, description="逗号分隔代码；省略=退订本 agent 全部租约"),
    ] = None,
):
    """退订指定代码或全部租约；只影响本 agent 自己的订阅。"""
    result = await UnsubscribeQuoteStream(_subscription_registry(request)).execute(
        agent_id=identity.agent.id, codes=codes
    )
    async with session_scope() as session:
        await audit_record(
            session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="stream.unsubscribe",
                subject_type="stream_subscription",
                subject_id=(codes or "*")[:64],
                result="success",
                detail={
                    "removed": (result.fact or {}).get("removed"),
                    "not_found": (result.fact or {}).get("not_found"),
                },
            ),
        )
        await session.commit()
    return api_ok(result.to_dict())


@router.get("/market-temperature")
async def market_temperature(request: Request):
    """盘中市场温度与情绪特征快照（只读）：赚钱效应 / 封板质量 / 板块联动 / 成交额变化。

    另给 0–100 温度分与规则化阶段标签（只描述与检索，不是交易指令）。
    缺分项不补 0：`fact.status`（ok/partial/stale/not_available）+ `fact.gaps[]` 说明；
    只用本地库与进程内行情流，不现场打上游。
    """
    result = await _container(request).get_market_temperature.execute()
    return api_ok(result.to_dict())


@router.get("/market-temperature/stock/{code}")
async def stock_temperature(
    request: Request,
    code: str,
    window_seconds: StockTempWindowQuery = 180,
    include_points: bool = True,
    include_relative_strength: bool = True,
):
    """个股盘中微观结构特征快照：VWAP 偏离 / 30s·60s 动量 / 量比 / 价量背离 / 五档失衡 / 封单变化。

    样本优先取进程内 3 秒行情流 ring（开启时），否则回退本地 quote_tick/quote_book（30s 快照）；
    无样本时 `fact.status=not_available` + `fact.gaps`（不报错、不编造）。
    """
    result = await _container(request).get_stock_temperature.execute(
        code,
        window_seconds=window_seconds,
        include_points=include_points,
        include_relative_strength=include_relative_strength,
    )
    return api_ok(result.to_dict())


@router.get("/market-temperature/sector/{sector_code}")
async def sector_temperature(
    request: Request,
    sector_code: str,
    kind: str | None = Query(None, pattern="^(industry|concept)$"),
):
    """板块盘中温度特征快照：相对同 kind 排名 / 涨停结构 / 连板龙头与跟随。

    成分涨停家数取本地涨停池 + 板块成员交集，龙头/跟随取当日情绪梯队在成分股中的匹配；
    本地板块表无此代码时 `gap=sector_temperature.unknown_sector`。
    """
    result = await _container(request).get_sector_temperature.execute(sector_code, kind=kind)
    return api_ok(result.to_dict())
