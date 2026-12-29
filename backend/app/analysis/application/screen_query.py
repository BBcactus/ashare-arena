"""选股查询用例：字段目录 → DSL → 横截面求值 → 排序分页 → 四段返回。

前端 REST 与 agent MCP 共用这一份用例（双访问层）：MCP 只把请求转给 REST，
两条链路最终都落到这里，字段口径、空值语义、排序规则不可能分叉。

分层：
- 本文件（application）负责执行计划与求值；
- `screen_repository` 负责按 `source` 批量读库；
- `screen_dsl` 负责校验与三值求值；`screen_fields` 是唯一字段目录。
"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any, Protocol

from app.analysis.application.limit_up_history_query import (
    MAX_CODES,
    EvaluateLimitUpHistory,
    LimitUpHistoryPort,
    LimitUpHistoryRequest,
)
from app.analysis.application.live_screen_overlay import (
    LIVE_QUOTE_MAX_AGE_SECONDS,
    apply_live_overlay,
    ensure_live_fields_supported,
    live_field_supported,
    quotes_stale,
)
from app.analysis.domain.indicators import MATERIALIZED_TYPES, Bar
from app.analysis.domain.screen_dsl import (
    Condition,
    ParsedQuery,
    Values,
    evaluate,
    match_condition,
    parse,
    resolve_operands,
    sort_items,
)
from app.analysis.domain.screen_fields import (
    DEFAULT_DISPLAY,
    FIELD_BY_NAME,
    FIELD_SPECS,
    IDENTITY_FIELDS,
    LHB_FIELD_NAMES,
    LIMIT_UP_HISTORY_FIELD_NAME,
    LIMIT_UP_HISTORY_WINDOW_DAYS,
    P2_PLANNED_FIELD_SPECS,
    WINDOW_FIELD_NAMES,
    FieldSpec,
)
from app.shared.infra.calendar import NoTradingDayError
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import (
    KLINE_READY,
    is_continuous_trading,
    now_cn,
    snapshot_as_of,
    to_cn,
    trade_date_of,
)

EVIDENCE = (
    "选股引擎 analysis/screen：kline_daily（不复权）+ stock_flow + fact_valuation + "
    "fact_indicator_daily（P1 指标物化，截面排名查询时算） + "
    "lhb_record/lhb_seat/lhb_seat_stats（P1 龙虎榜 N 日聚合，查询时算） + "
    "zt/zb/dt_pool + securities/dim_stock_status_history + sector_member/sector_member_snapshot/sector_meta + "
    "sector_flow_daily（板块涨幅/主力净额）+ sector_daily（占比水位）+ zt_pool；"
    "板块字段默认概念、多概念取涨幅最高者，历史日期用当日及之前最近的成分快照；"
    "空值不命中、排序空值恒最后"
)
LIVE_EVIDENCE = (
    "选股引擎 analysis/screen live=true：东财全市场实时快照（现价/开高低/累计量额/量比）"
    "+ kline_daily 截至 T-1 的箱体与均量历史 + securities 流通股本 + "
    "sector_flow_tick 板块涨幅聚合（sector_flow_daily 尚有时回退）；"
    "lhb_* 与 limit_up_seal_60d 为 T-1/已结束交易日口径；"
    "P1 用与盘后同一份 compute_indicators 现算（历史 Bar + 今日合成 Bar），"
    "截面排名按全市场实时值查询时算；仅内存计算，不写 kline_daily / "
    "fact_indicator_daily / screen_live_hit"
)
LIVE_SEMANTICS = {
    "volume": "当日截至 quote_as_of 的累计成交量/成交额；非全日终值",
    "vol_mult_20": "分子=当日累计量，分母=前 20 个已收盘交易日均量（不含今日）；盘中量比口径会随成交继续变化",
    "today_bar": "ma/ema/vol_ma/up_from_low/change_pct_*/drawdown_from_high_* 含今日合成 Bar（close=现价、high/low=实时开高低、volume=当日累计量）；vol_ma 当日分量是半日累计量口径",
    "box": "box_high_20 / box_low_20 / box_amp_20 窗口=T-20..T-1（不含今日）",
    "box_days_20": "从 T-1 往前连续振幅 < amp_cap（默认 0.15）的交易日数；amp_cap 可逐条件覆盖",
    "sector_change_pct": "板块成分股实时涨跌幅等权均值（sector_flow_tick 聚合）；tick 缺失/过期 null 并在 gaps 标明",
    "sector_main_net": "tick 聚合主力净额（成分股实时主力净额之和）；缺 tick 时 null",
    "limit_up": "按实时 change_pct 与 limit_pct 口径近似判定涨停/跌停（非交易所封板事实）",
    "persistence": "只活在本次查询内存；不写 kline_daily / fact_indicator_daily / screen_live_hit，不改盘后物化口径",
    "lhb": "龙虎榜窗口字段取 T-1 及之前已收盘交易日口径（含 T-1）；今日盘后榜单尚未发布，不混入今日盘中数据",
    "limit_up_seal_60d": "扫描日之前最近 60 个已结束交易日收盘涨停（不含今日盘中）；as_of 不改变窗口口径",
    "unsupported": "资金流/PE/PB/总市值(除 float_cap 现算)/涨停池细节 实时不可用；条件用到报 screen.live.unsupported_field，展示字段 null 标 .live_unavailable",
}
NEAR_MISS_LIMIT = 20


@dataclass(frozen=True, slots=True)
class LimitUpConstraint:
    """账户级「近 N 个已结束交易日收盘涨停」必要条件（由交易域已启用规则解析传入）。

    `ScreenQuery` 只做纯判断：它不知道规则存哪、谁授权的；作用范围、owner 归属与
    撤销/解绑的判定在调用方（交易规则用例）完成，这里只按传入的约束过滤。
    """

    rule_id: int | None
    days: int
    min_times: int = 1
    account_id: str | None = None
    agent_id: str | None = None
    source: str | None = None
    note: str = ""

    def condition_text(self) -> str:
        return (
            f"近{self.days}个已结束交易日至少{self.min_times}次收盘涨停"
            "（账户买入必要条件）"
        )


@dataclass(frozen=True, slots=True)
class SectorScope:
    """板块聚合的查询级锁定口径（不是 where 条件）。

    `kind` 缺省 concept；`name` 非空时只在这些板块内选股。名字是否存在由读适配器
    查 `sector_meta` 判定，未命中回 `indicator.sector_ambiguous`。
    """

    kind: str = "concept"
    name: str | None = None


@dataclass
class ScreenUniverse:
    """一次横截面装载的结果（日期已解析、数据已对齐到同一 trade_date）。"""

    trade_date: date
    is_exact_date: bool
    rows: list[Values]
    availability: dict[str, bool]
    data_version: str
    #: 当日 `fact_indicator_daily` 是否已物化；P1 字段依赖它（未跑 → indicator.not_ready）。
    indicators_ready: bool = True
    #: 板块成分是否退回了「今天的名单」（当日及之前没有快照）；是则标
    #: `sector.membership_as_of_today`，提示历史查询可能含未来函数。
    sector_membership_fallback: bool = False
    #: 龙虎榜窗口内「全市场当天没有任何记录」的窗口长度集合（数据未采集）。
    #: 命中窗口的字段为 null 时，item.missing 追加 `lhb.not_collected`。
    lhb_gap_windows: frozenset[int] = frozenset()
    #: live 模式：每个标的截至 T-1 的历史 Bar（供 overlay 拼今日合成 Bar 现算 P1）。
    history_bars: Mapping[str, tuple[Bar, ...]] = field(default_factory=dict)
    #: live 模式板块数据状态：tick（实时聚合）/daily（当日定格）/stale（tick 过期）/missing。
    live_sector_status: str | None = None
    live_sector_as_of: datetime | None = None


class ScreenMarketPort(Protocol):
    """读适配端口：`screen_repository` 实现，测试可用假实现。"""

    async def resolve_trade_date(self, requested: date | None) -> date | None:
        """返回 <= requested 的最近有日线的交易日；无数据返回 None。"""

    async def load(
        self,
        trade_date: date,
        *,
        is_exact_date: bool,
        sector: SectorScope | None = None,
        box_days_caps: Mapping[str, float] | None = None,
    ) -> ScreenUniverse | None:
        """装齐当日横截面；当日无任何日线时返回 None。

        `box_days_caps`：字段名 → 自定义振幅上限。带这个参数时，读适配器要按
        更长的回看窗口装载日线并在行里写 `override_key(field, cap)` 的值；
        缺省（None）仍只读物化的默认口径。
        """

    async def load_live_base(
        self,
        live_day: date,
        prev_trade_date: date,
        *,
        sector: SectorScope | None = None,
        box_days_caps: Mapping[str, float] | None = None,
        now: datetime | None = None,
    ) -> ScreenUniverse | None:
        """live 模式：只读 T-1 及之前的日线历史 + 今日板块/主数据，不读当日事实表。"""


class LiveQuotePort(Protocol):
    """盘中全市场快照端口（marketdata GetLiveScreenQuotes）。"""

    async def execute(self, codes: Sequence[str]) -> Any: ...


class TradingCalendarPort(Protocol):
    """交易日历端口（marketdata.calendar，按需 get_calendar）。"""

    async def get_calendar(self) -> Any: ...


@dataclass(frozen=True, slots=True)
class _Leaf:
    condition: Condition
    result: bool | None


@dataclass
class _Run:
    parsed: ParsedQuery
    universe: ScreenUniverse
    matched: list[tuple[Values, list[_Leaf]]] = field(default_factory=list)
    leaf_results: dict[str, list[_Leaf]] = field(default_factory=dict)
    #: 用到 `limit_up_seal_60d` 时：本次批量评估的窗口与计数（事实证据，不含逐票正文）。
    limit_up_history_meta: dict[str, Any] | None = None
    #: 账户级必要条件（为空时选股行为与旧版完全一致）。
    constraints: tuple[LimitUpConstraint, ...] = ()
    #: 每条约束的评估摘要与排除诊断（排序分页前的过滤结果）。
    account_constraints_meta: dict[str, Any] | None = None
    constraint_excluded: list[dict[str, Any]] = field(default_factory=list)
    #: live 模式的盘中口径元数据（fact.live）；非 live 为 None。
    live: dict[str, Any] | None = None
    live_as_of: datetime | None = None


class ScreenQuery:
    """结构化选股用例。构造注入读适配器，执行只做计算与投影。"""

    def __init__(
        self,
        market: ScreenMarketPort,
        *,
        limit_up_history: LimitUpHistoryPort | None = None,
        now: Any = None,
        constraints: Sequence[LimitUpConstraint] = (),
        live_quotes: LiveQuotePort | None = None,
        calendar: TradingCalendarPort | None = None,
        live_max_age_seconds: float = LIVE_QUOTE_MAX_AGE_SECONDS,
    ) -> None:
        self._market = market
        #: 近 60 日收盘涨停的只读事实端口；只有查询用到该字段或存在账户约束时才批量读。
        self._limit_up_history = limit_up_history
        self._now = now or now_cn
        self._constraints = tuple(constraints)
        self._live_quotes = live_quotes
        self._calendar = calendar
        self._live_max_age_seconds = float(live_max_age_seconds)
        for item in self._constraints:
            if (
                not (1 <= item.days <= 250)
                or not (1 <= item.min_times <= 20)
                or item.min_times > item.days
            ):
                raise InvalidArgument(
                    "账户条件参数非法：要求 1<=days<=250 且 1<=min_times<=20 且 min_times<=days",
                    code="screen.invalid_constraint",
                    detail={"rule_id": item.rule_id, "days": item.days, "min_times": item.min_times},
                )

    # -- 公共入口 -----------------------------------------------------------
    async def execute(self, payload: Any) -> ToolResult:
        parsed = parse(payload)
        run = await self._run(parsed)
        items = self._items(run)
        fact: dict[str, Any] = {
            "trade_date": run.universe.trade_date,
            "is_exact_date": run.universe.is_exact_date,
            "data_version": run.universe.data_version,
            "universe_count": len(run.universe.rows),
            "matched_count": len(run.matched),
            "items": items,
            "pagination": _pagination(parsed, len(run.matched)),
            "empty_reason": _empty_reason(run),
            "conditions": [condition.text for condition in parsed.conditions],
        }
        if run.limit_up_history_meta is not None:
            fact["limit_up_history"] = run.limit_up_history_meta
        if run.account_constraints_meta is not None:
            fact["account_constraints"] = run.account_constraints_meta
        if parsed.group_by:
            fact["groups"] = _groups(run)
        if run.live is not None:
            fact["live"] = run.live
        return ok(
            fact,
            evidence=LIVE_EVIDENCE if run.live is not None else EVIDENCE,
            as_of=run.live_as_of or snapshot_as_of(run.universe.trade_date, KLINE_READY),
        )

    async def explain(self, payload: Any) -> ToolResult:
        parsed = parse(payload)
        run = await self._run(parsed)
        per_condition = []
        for condition in parsed.conditions:
            leaves = [leaf for leaf in run.leaf_results.get(condition.field, []) if leaf.condition is condition]
            passed = sum(1 for leaf in leaves if leaf.result is True)
            absent = sum(1 for leaf in leaves if leaf.result is None)
            per_condition.append(
                {
                    "index": condition.index,
                    "text": condition.text,
                    "field": condition.field,
                    "passed": passed,
                    "missing": absent,
                }
            )
        for summary in (run.account_constraints_meta or {}).get("constraints") or []:
            per_condition.append(
                {
                    "index": None,
                    "kind": "account_constraint",
                    "rule_id": summary.get("rule_id"),
                    "text": summary.get("text"),
                    "field": LIMIT_UP_HISTORY_FIELD_NAME,
                    "passed": summary.get("hit", 0),
                    "missing": summary.get("unknown", 0),
                    "not_met": summary.get("complete_no_hit", 0),
                }
            )
        fact: dict[str, Any] = {
            "trade_date": run.universe.trade_date,
            "is_exact_date": run.universe.is_exact_date,
            "data_version": run.universe.data_version,
            "universe_count": len(run.universe.rows),
            "matched_count": len(run.matched),
            "empty_reason": _empty_reason(run),
            "conditions": [condition.text for condition in parsed.conditions],
            "per_condition": per_condition,
            "near_miss": _near_miss(run),
            "suggested_relaxations": _relaxations(per_condition, len(run.universe.rows)),
        }
        if run.limit_up_history_meta is not None:
            fact["limit_up_history"] = run.limit_up_history_meta
        if run.account_constraints_meta is not None:
            fact["account_constraints"] = run.account_constraints_meta
            fact["excluded_by_account_constraints"] = run.constraint_excluded[:NEAR_MISS_LIMIT]
        if run.live is not None:
            fact["live"] = run.live
        return ok(
            fact,
            evidence=LIVE_EVIDENCE if run.live is not None else EVIDENCE,
            as_of=run.live_as_of or snapshot_as_of(run.universe.trade_date, KLINE_READY),
        )

    # -- 内部 ---------------------------------------------------------------
    async def _run(self, parsed: ParsedQuery) -> _Run:
        if parsed.live:
            return await self._run_live(parsed)
        resolved = await self._market.resolve_trade_date(parsed.trade_date)
        if resolved is None:
            raise _no_data(parsed.trade_date)
        universe = await self._market.load(
            resolved,
            is_exact_date=parsed.trade_date is None or parsed.trade_date == resolved,
            sector=_sector_scope(parsed),
            box_days_caps=_box_days_caps(parsed),
        )
        if universe is None:
            raise _no_data(resolved)
        _ensure_fields_available(parsed, universe)
        _ensure_indicators_ready(parsed, universe)
        run = _Run(parsed=parsed, universe=universe, constraints=self._constraints)
        field_needed = LIMIT_UP_HISTORY_FIELD_NAME in _query_fields(parsed)
        if field_needed or run.constraints:
            await self._fill_limit_up_history(parsed, universe, run, field_needed=field_needed)
        _match_universe(parsed, run)
        return run

    async def _run_live(self, parsed: ParsedQuery) -> _Run:
        """盘中实时模式：时段/交易日闸门 → T-1 历史装载 → 全市场快照 → 内存现算。

        不读 `fact_indicator_daily`（当日未物化），也不写任何日线事实表。
        """
        if self._live_quotes is None or self._calendar is None:
            raise InvalidArgument(
                "live=true 需要行情快照端口与交易日历端口（live_quotes / calendar）；"
                "当前运行装配未注入，请改用盘后查询或检查 marketdata 装配",
                code="screen.live.unavailable",
            )
        load_live_base = getattr(self._market, "load_live_base", None)
        if not callable(load_live_base):
            raise InvalidArgument(
                "当前选股读适配器不支持 load_live_base，无法提供盘中实时选股",
                code="screen.live.unavailable",
            )
        moment = to_cn(self._now())
        if not is_continuous_trading(moment):
            raise InvalidArgument(
                "live=true 只在连续竞价时段（09:30-11:30 / 13:00-14:57）可用；"
                "盘前/午休/尾盘集合竞价/盘后请去掉 live 走盘后查询",
                code="screen.live.outside_session",
                detail={"now": moment.isoformat(), "sessions": ["09:30-11:30", "13:00-14:57"]},
            )
        day = trade_date_of(moment)
        try:
            calendar = await self._calendar.get_calendar()
            is_trading = calendar.is_trading_day(day, today=day)
        except (NoTradingDayError, DataUnavailable) as exc:
            raise DataUnavailable(
                "交易日历不可用，无法确认今日是否交易日",
                code="screen.live.calendar_unavailable",
                detail={"trade_date": day.isoformat()},
            ) from exc
        if not is_trading:
            raise InvalidArgument(
                f"{day.isoformat()} 不是交易日，live=true 无盘中快照可查",
                code="screen.live.not_trading",
                detail={"trade_date": day.isoformat(), "now": moment.isoformat()},
            )
        try:
            prev_day = calendar.prev_trading_day(day)
        except (NoTradingDayError, DataUnavailable) as exc:
            raise InvalidArgument(
                f"{day.isoformat()} 之前没有可用交易日，无法确定盘中选股的历史窗口",
                code="screen.live.history_missing",
                detail={"trade_date": day.isoformat()},
            ) from exc

        ensure_live_fields_supported(_live_eval_fields(parsed))
        caps = _box_days_caps(parsed)
        universe = await load_live_base(
            day,
            prev_day,
            sector=_sector_scope(parsed),
            box_days_caps=caps,
            now=moment,
        )
        if universe is None:
            raise InvalidArgument(
                f"缺少 {prev_day.isoformat()}（T-1）的历史日线，实时选股无法计算箱体/均量",
                code="screen.live.history_missing",
                detail={"trade_date": day.isoformat(), "prev_trade_date": prev_day.isoformat()},
            )
        _ensure_fields_available(parsed, universe, live=True)

        codes = tuple(str(row.get("code")) for row in universe.rows if row.get("code"))
        if not codes:
            raise InvalidArgument(
                "证券主数据为空或全部停用，无法进行盘中实时选股",
                code="screen.live.universe_empty",
                detail={"trade_date": day.isoformat()},
            )
        try:
            batch = await self._live_quotes.execute(codes)
        except DataUnavailable as exc:
            raise DataUnavailable(
                f"盘中行情快照不可用：{exc.message}",
                code="screen.live.quotes_unavailable",
                detail={"trade_date": day.isoformat(), "requested": len(codes)},
            ) from exc
        quotes = list(getattr(batch, "rows", ()) or ())
        failed_batches = int(getattr(batch, "failed_batches", 0) or 0)
        empty_codes = tuple(getattr(batch, "empty_codes", ()) or ())
        if not quotes:
            raise DataUnavailable(
                "盘中行情快照未返回任何标的，无法实时选股",
                code="screen.live.no_quotes",
                detail={
                    "trade_date": day.isoformat(),
                    "requested": len(codes),
                    "failed_batches": failed_batches,
                },
            )
        n_asof, n_stale = quotes_stale(
            quotes, now=moment, max_age_seconds=self._live_max_age_seconds
        )
        if n_asof and n_stale * 2 > n_asof:
            raise DataUnavailable(
                f"盘中行情快照已过期：{n_stale}/{n_asof} 个快照超过 "
                f"{self._live_max_age_seconds:.0f}s，不能冒充当前盘中数据",
                code="screen.live.quote_stale",
                detail={
                    "trade_date": day.isoformat(),
                    "stale_quotes": n_stale,
                    "with_as_of": n_asof,
                    "max_age_seconds": self._live_max_age_seconds,
                },
            )

        overlay = apply_live_overlay(
            universe.rows,
            universe.history_bars,
            live_day=day,
            prev_trade_date=prev_day,
            now=moment,
            quotes=quotes,
            empty_codes=empty_codes,
            failed_batches=failed_batches,
            box_days_caps=caps,
            quote_max_age_seconds=self._live_max_age_seconds,
        )
        universe.rows = overlay.rows
        universe.data_version = overlay.data_version
        universe.trade_date = day
        universe.is_exact_date = True

        gaps = list(overlay.gaps)
        sector_meta: dict[str, Any] | None = None
        if _needs_sector(parsed):
            status = universe.live_sector_status or "missing"
            sector_meta = {
                "status": status,
                "as_of": (
                    universe.live_sector_as_of.isoformat()
                    if universe.live_sector_as_of is not None
                    else None
                ),
                "membership_fallback": universe.sector_membership_fallback,
            }
            if status == "stale":
                gaps.append("screen.live.sector_tick_stale")
            elif status == "missing":
                gaps.append("screen.live.sector_tick_missing")
        live_meta: dict[str, Any] = {
            "enabled": True,
            "trade_date": day.isoformat(),
            "prev_trade_date": prev_day.isoformat(),
            "now": moment.isoformat(),
            "quote_as_of": overlay.quote_as_of.isoformat(),
            "quote_max_age_seconds": self._live_max_age_seconds,
            "coverage": overlay.coverage,
            "sector": sector_meta,
            "gaps": gaps,
            "semantics": dict(LIVE_SEMANTICS),
        }
        run = _Run(
            parsed=parsed,
            universe=universe,
            constraints=self._constraints,
            live=live_meta,
            live_as_of=overlay.quote_as_of,
        )
        # 近 N 日收盘涨停（字段或账户必要条件）用已结束交易日窗口；live 当天不算。
        field_needed = LIMIT_UP_HISTORY_FIELD_NAME in _query_fields(parsed)
        if field_needed or run.constraints:
            await self._fill_limit_up_history(parsed, universe, run, field_needed=field_needed)
        _match_universe(parsed, run)
        return run

    async def _fill_limit_up_history(
        self,
        parsed: ParsedQuery,
        universe: ScreenUniverse,
        run: _Run,
        *,
        field_needed: bool = True,
    ) -> None:
        """分批评估全 universe 的历史收盘涨停事实（每批 <= MAX_CODES，绝不逐票查库）。

        `limit_up_seal_60d` 字段与账户级必要条件共用 `EvaluateLimitUpHistory`（同一
        as_of / 交易日历窗口 / zt_pool 封板口径），因此筛选、解释与买入前复核逐票一致。
        未知不写 0：行值是 `unknown`，证据写进 items[].limit_up_history / account_constraints。
        分批只影响读取批次，不影响全市场匹配后再排序分页的结果。
        """
        if self._limit_up_history is None:
            raise InvalidArgument(
                f"字段 {LIMIT_UP_HISTORY_FIELD_NAME} 需要历史涨停事实端口（limit_up_history）",
                code="screen.field_unavailable",
                detail={"field": LIMIT_UP_HISTORY_FIELD_NAME, "table": "zt_pool"},
            )
        port = self._limit_up_history
        codes = [str(row.get("code")) for row in universe.rows if row.get("code")]
        # 同一 (days, min_times) 只查一次库：字段评估与账户条件、以及参数相同的多条规则共用结果。
        cache: dict[tuple[int, int], dict[str, Any]] = {}

        async def evaluated_for(days: int, min_times: int) -> dict[str, Any]:
            key = (days, min_times)
            if key not in cache:
                cache[key] = await _evaluate_batched(
                    port,
                    now=self._now,
                    codes=codes,
                    as_of=universe.trade_date,
                    days=days,
                    min_times=min_times,
                )
            return cache[key]

        if field_needed:
            evaluated = await evaluated_for(LIMIT_UP_HISTORY_WINDOW_DAYS, 1)
            by_code = evaluated["by_code"]
            for row in universe.rows:
                item = by_code.get(str(row.get("code")))
                if item is None:
                    row[LIMIT_UP_HISTORY_FIELD_NAME] = None
                    row["_limit_up_history"] = None
                    continue
                row[LIMIT_UP_HISTORY_FIELD_NAME] = item.get("status")
                row["_limit_up_history"] = _item_evidence(item)
            run.limit_up_history_meta = {
                "field": LIMIT_UP_HISTORY_FIELD_NAME,
                "as_of": evaluated["as_of"],
                "window": evaluated["window"],
                "counts": evaluated["counts"],
                "gap": evaluated["gap"],
                "evidence": evaluated["evidence"],
                "scanned": len(codes),
                "batches": evaluated["batches"],
            }
        if not run.constraints:
            return
        summaries: list[dict[str, Any]] = []
        for constraint in run.constraints:
            evaluated = await evaluated_for(constraint.days, constraint.min_times)
            by_code = evaluated["by_code"]
            counts = {"hit": 0, "complete_no_hit": 0, "unknown": 0}
            for row in universe.rows:
                item = by_code.get(str(row.get("code")))
                evidence = _constraint_evidence(constraint, item)
                row.setdefault("_account_limit_up", []).append(evidence)
                if evidence["status"] in counts:
                    counts[evidence["status"]] += 1
            summaries.append(
                {
                    "rule_id": constraint.rule_id,
                    "kind": "account_constraint",
                    "text": constraint.condition_text(),
                    "days": constraint.days,
                    "min_times": constraint.min_times,
                    "account_id": constraint.account_id,
                    "agent_id": constraint.agent_id,
                    "source": constraint.source,
                    "note": constraint.note,
                    "as_of": evaluated["as_of"],
                    "window": evaluated["window"],
                    "gap": evaluated["gap"],
                    "scanned": len(codes),
                    "batches": evaluated["batches"],
                    **counts,
                }
            )
        run.account_constraints_meta = {
            "applied": len(run.constraints),
            "constraints": summaries,
            "excluded_count": len(
                {str(item.get("code")) for item in run.constraint_excluded}
            ),
        }

    def _items(self, run: _Run) -> list[dict[str, Any]]:
        parsed = run.parsed
        rows = [row for row, _ in run.matched]
        rows = sort_items(rows, parsed.order_by)
        window = rows[parsed.offset : parsed.offset + parsed.limit]
        leaves_by_code = {row["code"]: leaves for row, leaves in run.matched}
        display = _display_fields(parsed)
        p1_display = tuple(name for name in display if name in WINDOW_FIELD_NAMES)
        lhb_used = tuple(
            name
            for name in {
                *display,
                *(condition.field for condition in parsed.conditions),
                *(condition.rhs.name for condition in parsed.conditions if condition.rhs),
            }
            if name in LHB_FIELD_NAMES
        )
        live = run.live
        snapshot = (
            str(live.get("quote_as_of") or live.get("now"))
            if live is not None
            else snapshot_as_of(run.universe.trade_date, KLINE_READY).isoformat()
        )
        sector_as_of = (
            live.get("sector", {}).get("as_of") if live and live.get("sector") else None
        )
        needs_sector = _needs_sector(parsed)
        items: list[dict[str, Any]] = []
        for row in window:
            item = {name: _out(row.get(name)) for name in display}
            leaves = leaves_by_code.get(row["code"], [])
            missing = [
                f"{leaf.condition.field}.null" for leaf in leaves if leaf.result is None
            ]
            for name in p1_display:  # 展示字段为 null 也要进 missing（停牌/次新可见）
                key = f"{name}.null"
                if row.get(name) is None and key not in missing:
                    missing.append(key)
            if live is not None:
                for name in display:
                    if not live_field_supported(name):
                        marker = f"{name}.live_unavailable"
                        if marker not in missing:
                            missing.append(marker)
                if row.get("_live_quote_missing") and "live.quote_missing" not in missing:
                    missing.append("live.quote_missing")
                if row.get("_live_quote_stale") and "live.quote_stale" not in missing:
                    missing.append("live.quote_stale")
                if needs_sector and live.get("sector"):
                    status = live["sector"].get("status")
                    if status == "stale" and "sector.live_tick_stale" not in missing:
                        missing.append("sector.live_tick_stale")
                    if status == "missing" and "sector.live_tick_missing" not in missing:
                        missing.append("sector.live_tick_missing")
            # 龙虎榜窗口里有「全市场当天无数据」的日期：null 是采集缺口，不是「没上榜」。
            if any(
                FIELD_BY_NAME[name].window in run.universe.lhb_gap_windows
                and row.get(name) is None
                for name in lhb_used
            ):
                missing.append("lhb.not_collected")
            item["missing"] = missing
            if LIMIT_UP_HISTORY_FIELD_NAME in _query_fields(parsed):
                evidence = row.get("_limit_up_history")
                if evidence is not None:
                    item["limit_up_history"] = evidence
                    if evidence.get("status") == "unknown":
                        marker = f"{LIMIT_UP_HISTORY_FIELD_NAME}.unknown"
                        if marker not in missing:
                            missing.append(marker)
            if run.constraints:
                item["account_constraints"] = list(row.get("_account_limit_up") or ())
            if run.universe.sector_membership_fallback and needs_sector:
                marker = "sector.membership_as_of_today"
                if marker not in missing:
                    missing.append(marker)
            if p1_display:
                item["indicators"] = {
                    name: _indicator_meta(name, row, snapshot, sector_as_of=sector_as_of)
                    for name in p1_display
                }
            item["matched"] = [
                {
                    "text": leaf.condition.text,
                    "field": leaf.condition.field,
                    "op": leaf.condition.op,
                    "expected": _out(expected),
                    "actual": _out(actual),
                    "passed": True,
                }
                for leaf in leaves
                if leaf.result is True
                for actual, expected in [resolve_operands(leaf.condition, row)]
            ]
            items.append(item)
        return items


# ---------------------------------------------------------------------------
# 纯函数辅助
# ---------------------------------------------------------------------------


def fields_catalog(*, category: str | None, phase: str | None) -> ToolResult:
    """`screen_fields` 的实现：字段目录的唯一出口。

    `phase` 缺省只看 P0（46 项，SKILL 与 agent 提示按 P0 写）；P1 指标层
    （窗口/箱体/排名）要显式传 `phase="P1"`，避免默认返回把工具响应撑大。
    """
    if phase is not None and phase not in ("P0", "P1", "P2"):
        raise InvalidArgument(
            f"phase 只能是 P0/P1/P2，收到 {phase!r}",
            code="screen.invalid_field",
            detail={"expected": ["P0", "P1", "P2"]},
        )
    selected = phase or "P0"
    if selected == "P2":
        specs: list[FieldSpec] = list(P2_PLANNED_FIELD_SPECS)
    else:
        specs = [spec for spec in FIELD_SPECS if spec.phase == selected]
    if category is not None:
        categories = {spec.category for spec in (*FIELD_SPECS, *P2_PLANNED_FIELD_SPECS)}
        if category not in categories:
            raise InvalidArgument(
                f"category 只能是 {'/'.join(sorted(categories))}，收到 {category!r}",
                code="screen.invalid_field",
                detail={"expected": sorted(categories)},
            )
        specs = [spec for spec in specs if spec.category == category]
    fact = {
        "phase": selected,
        "available": selected in ("P0", "P1"),
        "count": len(specs),
        "fields": [spec.to_dict() for spec in specs],
        "value_notes": {
            "p2": "P2 是计划/暂不做层：目录中 available=false 的字段无可靠数据源或引擎未实现，"
                  "不可用于 screen_query/screen_explain/screen_backtest，仅用于说明规划与原因",
            "ratio": "小数：0.05 = 5%",
            "multiple": "倍数：量比 2.34 / PE 18.5，不是百分数",
            "null": "字段为 null 时任何算子都不命中，会记进 items[].missing",
            "window": "窗口按交易日计；vol_mult/box_* 不含扫描日，ma/vol_ma 含扫描日",
            "rank": "rank_* 是当日全市场降序并列名次（1=最大），pct_rank_* 是 0..1 分位",
            "code": "code 条件支持 = / != / in / not_in，可带 sh/sz/bj 前缀，统一归一为 6 位",
            "live": "screen_query 传 live=true 走盘中实时口径：价量/箱体/均量/截面排名/板块涨幅现算，只看当前交易日，不写日线事实表",
        },
    }
    return ok(fact, evidence="字段目录 analysis/domain/screen_fields.py（唯一事实来源）")


async def _evaluate_batched(
    port: LimitUpHistoryPort,
    *,
    now: Any,
    codes: Sequence[str],
    as_of: date,
    days: int,
    min_times: int,
) -> dict[str, Any]:
    """按 `MAX_CODES` 分批读取并合并三态结果（每批一条多条 SQL，不逐票查库）。"""
    by_code: dict[str, dict[str, Any]] = {}
    counts = {"hit": 0, "complete_no_hit": 0, "unknown": 0}
    first_fact: dict[str, Any] | None = None
    evidence: Any = None
    batches = 0
    gaps: list[str | None] = []
    for start in range(0, len(codes), MAX_CODES):
        chunk = tuple(codes[start : start + MAX_CODES])
        batches += 1
        result = await EvaluateLimitUpHistory(port, now=now).execute(
            LimitUpHistoryRequest(
                codes=chunk,
                as_of=as_of,
                window_days=days,
                min_times=min_times,
            )
        )
        fact = result.fact or {}
        if first_fact is None:
            first_fact = fact
            evidence = result.evidence
        for item in fact.get("items") or []:
            code = str(item.get("code"))
            by_code[code] = item
            status = str(item.get("status") or "unknown")
            if status in counts:
                counts[status] += 1
        gaps.append(result.gap)
    if not codes:
        # 空 universe 不触库。
        first_fact = {"as_of": as_of.isoformat(), "window": None, "counts": dict(counts)}
    total = sum(counts.values())
    if total == 0:
        gap = None
    elif counts["unknown"] == total:
        gap = gaps[0] if gaps and all(g == gaps[0] for g in gaps) else "全部标的窗口资料不足，无法核实"
    elif counts["unknown"] > 0:
        gap = f"{counts['unknown']}/{total} 个标的窗口资料不足，无法核实"
    else:
        gap = None
    return {
        "by_code": by_code,
        "counts": counts,
        "window": (first_fact or {}).get("window"),
        "as_of": (first_fact or {}).get("as_of") or as_of.isoformat(),
        "gap": gap,
        "evidence": evidence,
        "batches": batches,
    }


def _item_evidence(item: Mapping[str, Any]) -> dict[str, Any]:
    window = item.get("window") or {}
    return {
        "status": item.get("status"),
        "as_of": item.get("as_of"),
        "window_start": window.get("start"),
        "window_end": window.get("end"),
        "window_days": window.get("days"),
        "mode": item.get("mode"),
        "min_times": item.get("min_times"),
        "hit_dates": list(item.get("hit_dates") or ()),
        "suspended_days": list(item.get("suspended_days") or ()),
        "unknown_days": list(item.get("unknown_days") or ()),
        "listed_date": item.get("listed_date"),
        "insufficient_history": item.get("insufficient_history"),
        "reason": item.get("reason"),
        "gap": item.get("gap"),
        "source": "zt_pool",
    }


def _constraint_evidence(
    constraint: LimitUpConstraint, item: Mapping[str, Any] | None
) -> dict[str, Any]:
    base = {
        "rule_id": constraint.rule_id,
        "kind": "account_constraint",
        "days": constraint.days,
        "min_times": constraint.min_times,
        "account_id": constraint.account_id,
        "agent_id": constraint.agent_id,
        "source": constraint.source,
    }
    if item is None:
        return {
            **base,
            "status": "unknown",
            "passed": False,
            "reason": "评估器未返回该标的的历史涨停事实",
            "gap": "screen.no_fact",
            "as_of": None,
            "window_start": None,
            "window_end": None,
            "hit_dates": [],
            "unknown_days": None,
            "suspended_days": None,
        }
    evidence = _item_evidence(item)
    status = str(evidence.get("status") or "unknown")
    return {
        **base,
        **evidence,
        "status": status,
        "passed": status == "hit",
    }


def _constraint_failures(
    row: Values, constraints: Sequence[LimitUpConstraint]
) -> list[dict[str, Any]]:
    """未通过账户必要条件的证据：hit 才通过；complete_no_hit 与 unknown 都排除但原因不同。"""
    evidence_by_rule = {
        item.get("rule_id"): item for item in (row.get("_account_limit_up") or ())
    }
    failures: list[dict[str, Any]] = []
    for constraint in constraints:
        evidence = evidence_by_rule.get(constraint.rule_id) or _constraint_evidence(constraint, None)
        if evidence.get("status") == "hit":
            continue
        status = evidence.get("status") or "unknown"
        failures.append(
            {
                "rule_id": constraint.rule_id,
                "kind": "account_constraint",
                "status": status,
                "failure_reason": "not_met" if status == "complete_no_hit" else "unverified",
                "text": constraint.condition_text(),
                "days": constraint.days,
                "min_times": constraint.min_times,
                "as_of": evidence.get("as_of"),
                "window_start": evidence.get("window_start"),
                "window_end": evidence.get("window_end"),
                "hit_dates": evidence.get("hit_dates") or [],
                "unknown_days": evidence.get("unknown_days"),
                "suspended_days": evidence.get("suspended_days"),
                "listed_date": evidence.get("listed_date"),
                "insufficient_history": evidence.get("insufficient_history"),
                "gap": evidence.get("gap"),
                "reason": evidence.get("reason"),
            }
        )
    return failures


def _match_universe(parsed: ParsedQuery, run: _Run) -> None:
    """对 universe 全量求值并应用账户约束（过滤不改变 universe 计数）。"""
    for row in run.universe.rows:
        leaves = [
            _Leaf(condition=condition, result=match_condition(condition, row))
            for condition in parsed.conditions
        ]
        for leaf in leaves:
            run.leaf_results.setdefault(leaf.condition.field, []).append(leaf)
        if evaluate(parsed.where, row) is not True:
            continue
        if run.constraints:
            failed = _constraint_failures(row, run.constraints)
            if failed:
                for evidence in failed:
                    run.constraint_excluded.append(
                        {
                            "code": row.get("code"),
                            "name": row.get("name"),
                            **evidence,
                        }
                    )
                continue
        run.matched.append((row, leaves))
    if run.account_constraints_meta is not None:
        run.account_constraints_meta["excluded_count"] = len(
            {str(item.get("code")) for item in run.constraint_excluded}
        )


def _display_fields(parsed: ParsedQuery) -> tuple[str, ...]:
    fields: list[str] = list(IDENTITY_FIELDS)
    for name in (*DEFAULT_DISPLAY, *parsed.include):
        if name not in fields:
            fields.append(name)
    return tuple(fields)


def _pagination(parsed: ParsedQuery, total: int) -> dict[str, int]:
    page = parsed.offset // parsed.limit + 1
    total_pages = math.ceil(total / parsed.limit) if total else 0
    return {
        "page": page,
        "page_size": parsed.limit,
        "total": total,
        "total_pages": total_pages,
    }


def _empty_reason(run: _Run) -> str | None:
    if len(run.universe.rows) == 0:
        return "universe.empty"
    if run.matched:
        return None
    if run.constraint_excluded:
        return "account_constraint.excluded"
    leaves = [leaf for group in run.leaf_results.values() for leaf in group]
    if leaves and all(leaf.result is None for leaf in leaves):
        return "data.not_ready"
    return "filter.too_strict"


def _groups(run: _Run) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for name in run.parsed.group_by:
        buckets: dict[Any, int] = {}
        for row, _leaves in run.matched:
            value = row.get(name)
            if value is None:
                continue
            keys = value if isinstance(value, (list, tuple)) else (value,)
            for key in keys:
                buckets[key] = buckets.get(key, 0) + 1
        ordered = sorted(buckets.items(), key=lambda item: (-item[1], str(item[0])))
        result.append(
            {
                "field": name,
                "buckets": [{"value": _out(key), "count": count} for key, count in ordered],
            }
        )
    return result


def _near_miss(run: _Run) -> list[dict[str, Any]]:
    if getattr(run.parsed.where, "op", None) != "and":
        return []
    matched_codes = {row["code"] for row, _leaves in run.matched}
    rows: list[dict[str, Any]] = []
    for row in run.universe.rows:
        if row["code"] in matched_codes:
            continue
        leaves = [
            _Leaf(condition=condition, result=match_condition(condition, row))
            for condition in run.parsed.conditions
        ]
        failed = [leaf for leaf in leaves if leaf.result is False]
        uncertain = [leaf for leaf in leaves if leaf.result is None]
        if len(failed) != 1 or uncertain:
            continue
        leaf = failed[0]
        actual, _expected = resolve_operands(leaf.condition, row)
        rows.append(
            {
                "code": row.get("code"),
                "name": row.get("name"),
                "failed_condition": leaf.condition.index,
                "text": leaf.condition.text,
                "actual": _out(actual),
            }
        )
    rows.sort(key=lambda item: str(item["code"]))
    return rows[:NEAR_MISS_LIMIT]


def _relaxations(per_condition: list[dict[str, Any]], universe_count: int) -> list[str]:
    hints: list[str] = []
    for row in per_condition:
        if universe_count and row["passed"] < universe_count:
            hints.append(
                f"放宽 {row['field']}：当前 {row['text']} 只通过 "
                f"{row['passed']}/{universe_count}"
            )
    return hints[:5]


def _live_eval_fields(parsed: ParsedQuery) -> set[str]:
    """live 模式里会参与求值/排序/分组的字段（include 只是展示，不支持时置空+标记）。"""
    return (
        set(parsed.used_fields)
        | {name for name, _direction in parsed.order_by}
        | set(parsed.group_by)
    )


def _query_fields(parsed: ParsedQuery) -> set[str]:
    """一次查询会碰到的全部字段名（条件 / 排序 / 分组 / 展示）。"""
    return (
        set(parsed.used_fields)
        | set(parsed.include)
        | {name for name, _direction in parsed.order_by}
        | set(parsed.group_by)
    )


def _needs_sector(parsed: ParsedQuery) -> bool:
    """只要用到板块字段、或显式锁定了板块，就需要装板块聚合数据。"""
    if parsed.sector_name is not None:
        return True
    return any(
        FIELD_BY_NAME[name].source_kind == "sector_agg"
        for name in _query_fields(parsed)
        if name in FIELD_BY_NAME
    )


def _sector_scope(parsed: ParsedQuery) -> SectorScope | None:
    if not _needs_sector(parsed):
        return None
    return SectorScope(kind=parsed.sector_kind, name=parsed.sector_name)


def _box_days_caps(parsed: ParsedQuery) -> dict[str, float] | None:
    """条件里写了 amp_cap 的字段 → 自定义振幅上限（缺省不传，仍读物化值）。"""
    caps = {
        condition.field: condition.amp_cap
        for condition in parsed.conditions
        if condition.amp_cap is not None
    }
    return caps or None


def _indicator_meta(
    name: str, row: Values, snapshot: str, *, sector_as_of: str | None = None
) -> dict[str, Any]:
    """P1 字段的展示元数据；板块字段额外带选中板块与动态标记（S3 convention）。"""
    spec = FIELD_BY_NAME[name]
    meta: dict[str, Any] = {
        "value": _out(row.get(name)),
        "window": spec.window,
        "as_of": sector_as_of if spec.source_kind == "sector_agg" and sector_as_of else snapshot,
    }
    if spec.source_kind == "sector_agg":
        meta["sector_kind"] = row.get("_sector_kind")
        meta["sector_name"] = row.get("_sector_name")
        meta["dynamic"] = bool(row.get("_sector_dynamic"))
        # 涨幅/主力净额的来源：收盘定格 sector_flow_daily 或盘中现算 tick。
        if name in ("sector_change_pct", "sector_main_net", "sector_rank"):
            meta["source"] = row.get("_sector_source")
    return meta


def _ensure_fields_available(
    parsed: ParsedQuery, universe: ScreenUniverse, *, live: bool = False
) -> None:
    for name in sorted(parsed.used_fields):
        spec = FIELD_BY_NAME[name]
        if live and (
            spec.source_kind in ("materialized", "cross_section")
            or name in {"float_cap", "volume_ratio", "is_limit_up", "is_limit_down"}
        ):
            continue
        tables = (
            ("sector_member", "sector_flow_daily")
            if spec.source_kind == "sector_agg"
            else (spec.source_table,)
        )
        for source_table in tables:
            if universe.availability.get(source_table, True):
                continue
            raise InvalidArgument(
                f"字段 {name} 依赖的 {source_table} 在 "
                f"{universe.trade_date.isoformat()} 没有数据（field_unavailable）",
                code="screen.field_unavailable",
                detail={"field": name, "table": source_table},
            )


def _ensure_indicators_ready(parsed: ParsedQuery, universe: ScreenUniverse) -> None:
    """P1 物化字段要等当日物化（15:32 任务）；未跑时明确报 `indicator.not_ready`。

    物化表存在但没有当日行时 `availability` 会说「表在」，所以这里单独看
    `indicators_ready`，避免误报成 `screen.field_unavailable`。板块聚合与截面
    排名查时现算，不依赖物化表，不在这里拦。
    """
    needed = _query_fields(parsed)
    p1 = sorted(
        name
        for name in needed
        if (spec := FIELD_BY_NAME.get(name)) is not None
        and spec.indicator_type in MATERIALIZED_TYPES
    )
    if not p1 or universe.indicators_ready:
        return
    raise InvalidArgument(
        f"{universe.trade_date.isoformat()} 的选股指标尚未物化（indicator.not_ready）；"
        "先跑 python -m scripts.backfill_indicators，或等 15:32 的 indicator 采集任务",
        code="indicator.not_ready",
        detail={"trade_date": universe.trade_date.isoformat(), "fields": p1},
    )


def _no_data(day: date | None) -> InvalidArgument:
    when = "请求的日期及之前" if day is not None else "全库"
    return InvalidArgument(
        f"{when}没有可用的日线数据（screen.trade_date.not_trading）；先确认采集是否完成",
        code="screen.trade_date.not_trading",
        detail={"trade_date": day.isoformat() if day else None},
    )


def _out(value: Any) -> Any:
    """把求值用的 Python 值转成响应里的 JSON 形状（时刻转字符串）。"""
    if isinstance(value, time):
        return value.strftime("%H:%M:%S")
    if isinstance(value, tuple):
        return [_out(item) for item in value]
    return value


__all__ = [
    "EVIDENCE",
    "LIVE_EVIDENCE",
    "LIVE_SEMANTICS",
    "LimitUpConstraint",
    "LiveQuotePort",
    "ScreenMarketPort",
    "ScreenQuery",
    "ScreenUniverse",
    "SectorScope",
    "TradingCalendarPort",
    "fields_catalog",
]
