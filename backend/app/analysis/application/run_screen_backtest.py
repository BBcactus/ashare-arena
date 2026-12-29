"""选股回测用例：条件 + 日期区间 → 逐日命中 → T+N 前向收益 → 市场情绪分层统计。

只读用例：不写任何表、不下单、不触发交易。分层与口径：

- 本文件（application）：请求校验（domain）、按信号日分块调度读端口、逐日求值、
  前向收益汇总统计、分页与四段返回；全程只做计算，不知道 SQL；
- `screen_backtest_repository`（infrastructure）：按块批量装载日线/情绪池/指标，
  避免逐日逐股 N+1；
- `screen_backtest`（domain）：边界常量、前向收益口径、情绪分桶、收益统计。

为什么不复用单日选股接口逐日循环：实测 `SqlScreenMarket.load()` 单日 1.8–3.1s，
60 个信号日回测要 2–3 分钟且每次全表重查；这里按块（`SIGNAL_CHUNK_DAYS` 个信号日）
一次 SQL 取齐该块的回看与前向窗口，算完即丢。
"""

from __future__ import annotations

import asyncio
import math
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any, Protocol

from app.analysis.application.screen_query import ScreenUniverse, _evaluate_batched, _item_evidence
from app.analysis.domain.indicators import MATERIALIZED_TYPES
from app.analysis.domain.screen_backtest import (
    DEFAULT_TIMEOUT_SECONDS,
    EXCLUDED_REASONS,
    MAX_BACKTEST_CODES,
    MAX_BACKTEST_LIMIT,
    MAX_BACKTEST_OFFSET_SPAN,
    MAX_CALENDAR_SPAN_DAYS,
    MAX_FORWARD_DAYS,
    MAX_FORWARD_PERIODS,
    MAX_MATCHED_SAMPLES,
    MAX_SAMPLE_LIMIT,
    MAX_SIGNAL_DAYS,
    MIN_FORWARD_DAYS,
    SENTIMENT_BUCKETS,
    SENTIMENT_RULE,
    SENTIMENT_SOURCE,
    SIGNAL_CHUNK_DAYS,
    STATUS_OK,
    STATUS_PENDING,
    SUPPORTED_FIELD_NAMES,
    SUPPORTED_SOURCE_KINDS,
    UNSUPPORTED_FIELD_NAMES,
    BacktestRequest,
    ForwardOutcome,
    ForwardPriceSource,
    PoolCounts,
    ScreenBacktestTimeout,
    classify_sentiment,
    forward_outcome,
    indicator_columns,
    needed_source_kinds,
    needed_tables,
    needs_cross_ranks,
    needs_indicators,
    parse_backtest_request,
    summarize_returns,
)
from app.analysis.domain.screen_dsl import Values, evaluate, match_condition, sort_items
from app.analysis.domain.screen_fields import (
    FIELD_BY_NAME,
    LIMIT_UP_HISTORY_FIELD_NAME,
    LIMIT_UP_HISTORY_WINDOW_DAYS,
)
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import KLINE_READY, combine_cn, now_cn

EVIDENCE = (
    "选股回测 analysis/screen/backtest（只读，不写库不下单）：信号基于 T 日收盘后 "
    "kline_daily（不复权原价）+ stock_flow + fact_valuation + fact_indicator_daily（按需）"
    " + zt/zb/dt_pool + lhb_record/lhb_seat（按需，T 日及之前已收盘口径）"
    " + sector_flow_daily/sector_daily（按需） + limit_up_seal_60d（按需，T 日之前 "
    "60 个已结束交易日）；箱体 amp_cap 覆写按信号日现算；前向收益 = T+1 开盘入场 / T+N 收盘出场（两端都有复权价才用 "
    "adj_open/adj_close，否则两端统一用不复权 open/close）；情绪分层 = 当日 zt_pool/zb_pool "
    "distinct code 计数按固定阈值分桶，池数据未覆盖记 unknown；缺数据/停牌/涨跌停无法成交"
    "显式计入 excluded 不当 0"
)
_FORWARD_NAMES = {
    "entry_no_bar": "T+1 无日线（停牌/未上市/无数据），无法入场",
    "entry_limit_up": "T+1 开盘价 >= 涨停价（一字/涨停开盘无法买入）",
    "exit_no_bar": "T+N 无日线（停牌/退市/无数据），无法出场",
    "exit_limit_down": "T+N 收盘价 <= 跌停价（跌停无法卖出）",
    "price_missing": "所需开/收盘价或前收盘缺失/非正，无法定价",
}


@dataclass(frozen=True, slots=True)
class BacktestChunkRequest:
    """一个回测块（若干连续信号日）的装载需求。"""

    signal_dates: tuple[date, ...]
    calendar: tuple[date, ...]
    forward_days: tuple[int, ...]
    needed_tables: frozenset[str]
    needs_indicators: bool
    #: 是否有条件/输出用到截面排名（rank_*/pct_rank_*）；否则跳过全市场排名计算。
    needs_cross_ranks: bool
    #: 需要从 fact_indicator_daily 读取的最小指标列（只取用到的，避免整表 select *）。
    indicator_columns: frozenset[str]
    codes: tuple[str, ...] | None
    #: 字段来源类型（lhb_agg / sector_agg / limit_up_history 等），供装载器按需加载。
    source_kinds: frozenset[str] = frozenset()
    #: 条件里的 amp_cap 覆写（按信号日现算 box_days_*）。
    box_days_caps: Mapping[str, float] | None = None
    sector_kind: str = "concept"
    sector_name: str | None = None


@dataclass(slots=True)
class ScreenBacktestDay:
    """单个信号日的横截面 + 该块的前向价格源 + 当日池计数。"""

    universe: ScreenUniverse
    prices: ForwardPriceSource
    pool_counts: PoolCounts | None


class ScreenBacktestMarketPort(Protocol):
    """回测读端口：`screen_backtest_repository` 实现，测试可用假实现。"""

    async def calendar(self, start_date: date, end_date: date) -> tuple[date, ...]:
        """交易日历（kline_daily 的 distinct trade_date 升序，覆盖区间两侧的
        回看/前向窗口；不得早于 `start_date` 前 5 个交易日、不得晚于
        `end_date` 后 `MAX_FORWARD_DAYS` 个交易日）；无数据返回空元组。"""

    async def load_chunk(self, request: BacktestChunkRequest) -> list[ScreenBacktestDay | None]:
        """按块批量装齐每个信号日；返回顺序与 `request.signal_dates` 一致。

        某信号日无横截面时对应位置返回 None；前向价格覆盖到
        `signal_dates[-1] + max(forward_days)` 个交易日（不够则到日历末尾）。
        """


@dataclass(slots=True)
class _PeriodAcc:
    samples: int = 0
    valid: int = 0
    pending: int = 0
    excluded: int = 0
    wins: int = 0
    returns: list[float] = field(default_factory=list)
    excluded_by_reason: dict[str, int] = field(
        default_factory=lambda: {reason: 0 for reason in EXCLUDED_REASONS}
    )
    basis_adj: int = 0
    basis_raw: int = 0

    def add(self, outcome: ForwardOutcome) -> None:
        self.samples += 1
        if outcome.status == STATUS_OK:
            if outcome.ret is None or outcome.basis not in ("adj", "raw"):
                raise ValueError(f"ok 结果缺收益或基准: {outcome!r}")
            self.valid += 1
            self.returns.append(outcome.ret)
            if outcome.ret > 0:
                self.wins += 1
            if outcome.basis == "adj":
                self.basis_adj += 1
            else:
                self.basis_raw += 1
        elif outcome.status == STATUS_PENDING:
            self.pending += 1
        else:
            self.excluded += 1
            self.excluded_by_reason[outcome.status] += 1


@dataclass(slots=True)
class _Collector:
    forward_days: tuple[int, ...]
    overall: dict[int, _PeriodAcc] = field(default_factory=dict)
    by_sentiment: dict[int, dict[str, _PeriodAcc]] = field(default_factory=dict)
    matched_total: int = 0
    universe_evaluated_rows: int = 0
    missing_by_field: dict[str, int] = field(default_factory=dict)
    day_sentiment_counts: dict[str, int] = field(
        default_factory=lambda: {bucket: 0 for bucket in SENTIMENT_BUCKETS}
    )
    day_with_hits_counts: dict[str, int] = field(
        default_factory=lambda: {bucket: 0 for bucket in SENTIMENT_BUCKETS}
    )
    any_leaf_value: bool = False

    def __post_init__(self) -> None:
        for period in self.forward_days:
            self.overall[period] = _PeriodAcc()
            self.by_sentiment[period] = {bucket: _PeriodAcc() for bucket in SENTIMENT_BUCKETS}

    def add_outcome(self, period: int, sentiment: str, outcome: ForwardOutcome) -> None:
        self.overall[period].add(outcome)
        self.by_sentiment[period][sentiment].add(outcome)


class RunScreenBacktest:
    """只读选股回测用例；构造注入读端口，执行只做计算与投影。"""

    def __init__(
        self,
        market: ScreenBacktestMarketPort,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_matched_samples: int = MAX_MATCHED_SAMPLES,
        limit_up_history: Any | None = None,
        now: Callable[[], datetime] = now_cn,
    ) -> None:
        if timeout_seconds <= 0:
            raise InvalidArgument(
                "timeout_seconds 必须为正数",
                code="screen.backtest.invalid_request",
                detail={"timeout_seconds": timeout_seconds},
            )
        if max_matched_samples < 1:
            raise InvalidArgument(
                "max_matched_samples 必须 >= 1",
                code="screen.backtest.invalid_request",
                detail={"max_matched_samples": max_matched_samples},
            )
        self._market = market
        self._timeout_seconds = float(timeout_seconds)
        self._max_matched_samples = max_matched_samples
        self._limit_up_history = limit_up_history
        self._now = now

    async def execute(self, payload: Any) -> ToolResult:
        request = parse_backtest_request(payload)
        signal_dates: tuple[date, ...] = ()
        try:
            async with asyncio.timeout(self._timeout_seconds):
                calendar = tuple(await self._market.calendar(request.start_date, request.end_date))
                if not calendar:
                    raise InvalidArgument(
                        "交易日历为空（kline_daily 没有日线数据），无法回测",
                        code="screen.backtest.no_trading_days",
                        detail={
                            "start_date": request.start_date.isoformat(),
                            "end_date": request.end_date.isoformat(),
                        },
                    )
                lo = bisect_left(calendar, request.start_date)
                hi = bisect_right(calendar, request.end_date)
                signal_dates = calendar[lo:hi]
                if not signal_dates:
                    raise InvalidArgument(
                        f"[{request.start_date.isoformat()}, {request.end_date.isoformat()}] "
                        f"内没有交易日（日历范围 {calendar[0].isoformat()}.."
                        f"{calendar[-1].isoformat()}）",
                        code="screen.backtest.no_trading_days",
                        detail={
                            "start_date": request.start_date.isoformat(),
                            "end_date": request.end_date.isoformat(),
                            "calendar_first": calendar[0].isoformat(),
                            "calendar_last": calendar[-1].isoformat(),
                        },
                    )
                if len(signal_dates) > MAX_SIGNAL_DAYS:
                    raise InvalidArgument(
                        f"区间内有 {len(signal_dates)} 个交易日，超过上限 "
                        f"{MAX_SIGNAL_DAYS}；请缩短日期区间",
                        code="screen.backtest.range_too_wide",
                        detail={
                            "signal_days": len(signal_dates),
                            "max_signal_days": MAX_SIGNAL_DAYS,
                        },
                    )
                collector, days, last_used_day = await self._run(request, calendar, signal_dates)
        except TimeoutError as exc:
            raise ScreenBacktestTimeout(
                f"回测超过 {self._timeout_seconds:g}s 未完成，请缩短日期区间、"
                "减少条件字段（尤其 P1 指标类）或缩小 codes 股票池后重试",
                detail={
                    "timeout_seconds": self._timeout_seconds,
                    "signal_days": len(signal_dates),
                    "start_date": request.start_date.isoformat(),
                    "end_date": request.end_date.isoformat(),
                },
            ) from exc
        return self._result(request, calendar, signal_dates, collector, days, last_used_day)

    async def _run(
        self,
        request: BacktestRequest,
        calendar: tuple[date, ...],
        signal_dates: Sequence[date],
    ) -> tuple[_Collector, list[dict[str, Any]], date]:
        query_fields = request.query_fields
        needed = needed_tables(query_fields)
        want_indicators = needs_indicators(query_fields)
        want_cross_ranks = needs_cross_ranks(query_fields)
        want_indicator_columns = indicator_columns(query_fields)
        source_kinds = needed_source_kinds(query_fields)
        box_caps = request.box_days_caps or None
        collector = _Collector(
            forward_days=request.forward_days,
            missing_by_field={name: 0 for name in sorted(request.used_fields)},
        )
        days: list[dict[str, Any]] = []
        for chunk_start in range(0, len(signal_dates), SIGNAL_CHUNK_DAYS):
            chunk_dates = tuple(signal_dates[chunk_start : chunk_start + SIGNAL_CHUNK_DAYS])
            chunk = BacktestChunkRequest(
                signal_dates=chunk_dates,
                calendar=calendar,
                forward_days=request.forward_days,
                needed_tables=needed,
                needs_indicators=want_indicators,
                needs_cross_ranks=want_cross_ranks,
                indicator_columns=want_indicator_columns,
                codes=request.codes,
                source_kinds=source_kinds,
                box_days_caps=box_caps,
                sector_kind=request.sector_kind,
                sector_name=request.sector_name,
            )
            loaded = await self._market.load_chunk(chunk)
            if len(loaded) != len(chunk_dates):
                raise InvalidArgument(
                    "回测读端口返回的信号日数量与请求不一致",
                    code="screen.backtest.day_unavailable",
                    detail={
                        "chunk": [d.isoformat() for d in chunk_dates],
                        "returned": len(loaded),
                    },
                )
            for day_date, day in zip(chunk_dates, loaded, strict=True):
                if day is None:
                    raise InvalidArgument(
                        f"{day_date.isoformat()} 没有可用的横截面数据（停牌/未采集），无法回测",
                        code="screen.backtest.day_unavailable",
                        detail={"trade_date": day_date.isoformat()},
                    )
                need_limit_up = LIMIT_UP_HISTORY_FIELD_NAME in request.query_fields
                limit_up_meta = (
                    await self._fill_limit_up_history(day) if need_limit_up else None
                )
                day_info = self._process_day(request, calendar, day_date, day, collector)
                if limit_up_meta is not None:
                    day_info["limit_up_history"] = limit_up_meta
                days.append(day_info)
        last_signal_idx = bisect_left(calendar, signal_dates[-1])
        last_used_idx = min(last_signal_idx + max(request.forward_days), len(calendar) - 1)
        return collector, days, calendar[last_used_idx]

    async def _fill_limit_up_history(self, day: ScreenBacktestDay) -> dict[str, Any]:
        """按信号日装入历史涨停三态值（与单日选股同一评估器/窗口口径）。"""
        if self._limit_up_history is None:
            raise InvalidArgument(
                f"字段 {LIMIT_UP_HISTORY_FIELD_NAME} 需要历史涨停事实端口（limit_up_history）",
                code="screen.field_unavailable",
                detail={"field": LIMIT_UP_HISTORY_FIELD_NAME, "table": "zt_pool"},
            )
        codes = [str(row.get("code")) for row in day.universe.rows if row.get("code")]
        evaluated = await _evaluate_batched(
            self._limit_up_history,
            now=self._now,
            codes=codes,
            as_of=day.universe.trade_date,
            days=LIMIT_UP_HISTORY_WINDOW_DAYS,
            min_times=1,
        )
        by_code = evaluated["by_code"]
        for row in day.universe.rows:
            item = by_code.get(str(row.get("code")))
            if item is None:
                row[LIMIT_UP_HISTORY_FIELD_NAME] = None
                row["_limit_up_history"] = None
                continue
            row[LIMIT_UP_HISTORY_FIELD_NAME] = item.get("status")
            row["_limit_up_history"] = _item_evidence(item)
        return {
            "field": LIMIT_UP_HISTORY_FIELD_NAME,
            "as_of": evaluated["as_of"],
            "window": evaluated["window"],
            "counts": evaluated["counts"],
            "gap": evaluated["gap"],
            "evidence": evaluated["evidence"],
            "scanned": len(codes),
            "batches": evaluated["batches"],
        }

    # -- 单信号日 ------------------------------------------------------------

    def _process_day(
        self,
        request: BacktestRequest,
        calendar: tuple[date, ...],
        day_date: date,
        day: ScreenBacktestDay,
        collector: _Collector,
    ) -> dict[str, Any]:
        universe = day.universe
        if universe.trade_date != day_date:
            raise InvalidArgument(
                f"回测读端口返回的横截面日期 {universe.trade_date.isoformat()} 与信号日 "
                f"{day_date.isoformat()} 不一致",
                code="screen.backtest.day_unavailable",
                detail={
                    "trade_date": day_date.isoformat(),
                    "universe_trade_date": universe.trade_date.isoformat(),
                },
            )
        _ensure_backtest_fields_available(request, universe)
        _ensure_backtest_indicators_ready(request, universe)

        sentiment, sentiment_metrics = classify_sentiment(day.pool_counts)
        rows = universe.rows
        universe_count = len(rows)
        collector.universe_evaluated_rows += universe_count
        collector.day_sentiment_counts[sentiment] += 1

        condition_fields = sorted(request.used_fields)
        matched: list[Values] = []
        for row in rows:
            for name in condition_fields:
                if row.get(name) is None:
                    collector.missing_by_field[name] += 1
            if request.conditions:
                leaf_results = [match_condition(c, row) for c in request.conditions]
                if any(result is not None for result in leaf_results):
                    collector.any_leaf_value = True
            else:
                collector.any_leaf_value = True
            if evaluate(request.where, row) is True:
                matched.append(row)

        matched_count = len(matched)
        if matched_count:
            collector.day_with_hits_counts[sentiment] += 1
        collector.matched_total += matched_count
        if collector.matched_total > self._max_matched_samples:
            raise InvalidArgument(
                f"命中样本累计 {collector.matched_total} 条，超过上限 "
                f"{self._max_matched_samples}；请收紧条件或缩短日期区间",
                code="screen.backtest.too_many_samples",
                detail={
                    "matched_total": collector.matched_total,
                    "max_matched_samples": self._max_matched_samples,
                    "trade_date": day_date.isoformat(),
                },
            )

        ordered = sort_items(matched, request.order_by)
        samples: list[dict[str, Any]] = []
        sample_codes: list[str] = []
        for index, row in enumerate(ordered):
            code = str(row.get("code"))
            raw_name = row.get("name")
            code_name = raw_name if isinstance(raw_name, str) else None
            outcomes = {
                period: forward_outcome(
                    day.prices,
                    code=code,
                    name=code_name,
                    signal_date=day_date,
                    calendar=calendar,
                    period=period,
                )
                for period in request.forward_days
            }
            for period, outcome in outcomes.items():
                collector.add_outcome(period, sentiment, outcome)
            if index >= request.sample_limit:
                continue
            sample_codes.append(code)
            sample: dict[str, Any] = {
                "code": code,
                "name": _json_value(raw_name),
                "board": _json_value(row.get("board")),
                "is_st": _json_value(row.get("is_st")),
                "close": _json_value(row.get("close")),
            }
            for field_name in request.include:
                sample[field_name] = _json_value(row.get(field_name))
            sample["forward"] = {
                str(period): _outcome_dict(outcome) for period, outcome in outcomes.items()
            }
            samples.append(sample)

        return {
            "trade_date": day_date.isoformat(),
            "sentiment": sentiment,
            "sentiment_metrics": sentiment_metrics,
            "universe_count": universe_count,
            "matched_count": matched_count,
            "sample_codes": sample_codes,
            "samples": samples,
            "samples_truncated": matched_count > len(samples),
        }

    # -- 汇总与返回 ----------------------------------------------------------

    def _result(
        self,
        request: BacktestRequest,
        calendar: tuple[date, ...],
        signal_dates: Sequence[date],
        collector: _Collector,
        days: list[dict[str, Any]],
        last_used_day: date,
    ) -> ToolResult:
        days_with_hits = sum(1 for day in days if day["matched_count"] > 0)
        if collector.universe_evaluated_rows == 0:
            empty_reason: str | None = "universe.empty"
        elif collector.matched_total > 0:
            empty_reason = None
        elif not collector.any_leaf_value:
            empty_reason = "data.not_ready"
        else:
            empty_reason = "filter.too_strict"

        total_days = len(days)
        page = request.offset // request.limit + 1
        total_pages = math.ceil(total_days / request.limit) if total_days else 0
        page_days = days[request.offset : request.offset + request.limit]

        fact: dict[str, Any] = {
            "range": {
                "start_date": request.start_date.isoformat(),
                "end_date": request.end_date.isoformat(),
                "first_signal_date": signal_dates[0].isoformat(),
                "last_signal_date": signal_dates[-1].isoformat(),
                "signal_days": len(signal_dates),
                "universe_evaluated_rows": collector.universe_evaluated_rows,
                "code_filter": list(request.codes) if request.codes is not None else None,
            },
            "query": {
                "conditions": [
                    {
                        "index": condition.index,
                        "field": condition.field,
                        "op": condition.op,
                        "value": _json_value(condition.value),
                        "text": condition.text,
                    }
                    for condition in request.conditions
                ],
                "include": list(request.include),
                "order_by": [[name, direction] for name, direction in request.order_by],
                "used_fields": sorted(request.used_fields),
                "query_fields": sorted(request.query_fields),
                "sector_kind": request.sector_kind,
                "sector_name": request.sector_name,
                "box_days_caps": dict(request.box_days_caps) if request.box_days_caps else {},
            },
            "forward": {
                "periods": list(request.forward_days),
                "signal_timing": "T 日收盘后（15:30 定格口径；所有输入只读 <=T 的数据）",
                "entry": "T+1 开盘价（T+1 = 交易日历上 T 之后第 1 个交易日）",
                "exit": "T+N 收盘价（T+N = 交易日历上 T 之后第 N 个交易日）",
                "price_basis": (
                    "两端都有复权价（adj_open / adj_close）才用复权（basis=adj），"
                    "否则两端统一用不复权原价（open / close，basis=raw），不混用"
                ),
                "trading_calendar": "kline_daily distinct trade_date；周末/节假日不是交易日",
                "unexecutable": _FORWARD_NAMES,
                "statistics": (
                    "samples = valid + pending + excluded；excluded 含无法成交/无法定价"
                    "（不当 0 收益）；pending = T+1 或 T+N 超出交易日历；胜率 = 收益 > 0 的 "
                    "valid 样本占比；valid = 0 时胜率/均值/中位数返回 null"
                ),
            },
            "sentiment": {
                "rule": SENTIMENT_RULE,
                "source": SENTIMENT_SOURCE,
                "buckets": list(SENTIMENT_BUCKETS),
                "day_counts": collector.day_sentiment_counts,
                "days_with_hits": collector.day_with_hits_counts,
            },
            "summary": {
                "signal_days_total": len(signal_dates),
                "signal_days_with_hits": days_with_hits,
                "matched_total": collector.matched_total,
                "missing_by_field": collector.missing_by_field,
                "empty_reason": empty_reason,
                "by_forward": {
                    str(period): _period_summary(
                        collector.overall[period],
                        {
                            bucket: collector.by_sentiment[period][bucket]
                            for bucket in SENTIMENT_BUCKETS
                        },
                    )
                    for period in request.forward_days
                },
            },
            "days": page_days,
            "pagination": {
                "page": page,
                "page_size": request.limit,
                "total": total_days,
                "total_pages": total_pages,
            },
            "limits": {
                "max_calendar_span_days": MAX_CALENDAR_SPAN_DAYS,
                "max_signal_days": MAX_SIGNAL_DAYS,
                "max_matched_samples": self._max_matched_samples,
                "min_forward_days": MIN_FORWARD_DAYS,
                "max_forward_days": MAX_FORWARD_DAYS,
                "max_forward_periods": MAX_FORWARD_PERIODS,
                "max_codes": MAX_BACKTEST_CODES,
                "max_limit": MAX_BACKTEST_LIMIT,
                "max_offset_span": MAX_BACKTEST_OFFSET_SPAN,
                "max_sample_limit": MAX_SAMPLE_LIMIT,
                "timeout_seconds": self._timeout_seconds,
            },
            "fields_scope": {
                "supported_count": len(SUPPORTED_FIELD_NAMES),
                "unsupported_count": len(UNSUPPORTED_FIELD_NAMES),
                "supported_source_kinds": list(SUPPORTED_SOURCE_KINDS),
                "unsupported_fields": list(UNSUPPORTED_FIELD_NAMES),
            },
        }
        return ok(fact, evidence=EVIDENCE, as_of=combine_cn(last_used_day, KLINE_READY))


def _ensure_backtest_fields_available(request: BacktestRequest, universe: ScreenUniverse) -> None:
    for name in sorted(request.query_fields):
        spec = FIELD_BY_NAME[name]
        tables: tuple[str, ...] = tuple(
            spec.source_tables or ((spec.source_table,) if spec.source_table else ())
        )
        for source_table in tables:
            if universe.availability.get(source_table, True):
                continue
            raise InvalidArgument(
                f"字段 {name} 依赖的 {source_table} 在 "
                f"{universe.trade_date.isoformat()} 没有数据（field_unavailable）",
                code="screen.field_unavailable",
                detail={
                    "trade_date": universe.trade_date.isoformat(),
                    "field": name,
                    "table": source_table,
                },
            )


def _needs_materialized_indicator(name: str) -> bool:
    spec = FIELD_BY_NAME.get(name)
    if spec is None:
        return False
    if spec.indicator_type in MATERIALIZED_TYPES:
        return True
    if spec.source_kind == "cross_section":
        tables = spec.source_tables or ((spec.source_table,) if spec.source_table else ())
        return "fact_indicator_daily" in tables
    return False


def _ensure_backtest_indicators_ready(request: BacktestRequest, universe: ScreenUniverse) -> None:
    needed = sorted(name for name in request.query_fields if _needs_materialized_indicator(name))
    if not needed or universe.indicators_ready:
        return
    raise InvalidArgument(
        f"{universe.trade_date.isoformat()} 的选股指标尚未物化（indicator.not_ready）；"
        "先跑 python -m scripts.backfill_indicators，或等 15:32 的 indicator 采集任务",
        code="indicator.not_ready",
        detail={"trade_date": universe.trade_date.isoformat(), "fields": needed},
    )


def _outcome_dict(outcome: ForwardOutcome) -> dict[str, Any]:
    return {
        "status": outcome.status,
        "return": None if outcome.ret is None else round(outcome.ret, 6),
        "basis": outcome.basis,
        "entry_date": outcome.entry_date.isoformat() if outcome.entry_date else None,
        "exit_date": outcome.exit_date.isoformat() if outcome.exit_date else None,
    }


def _period_summary(acc: _PeriodAcc, by_sentiment: Mapping[str, _PeriodAcc]) -> dict[str, Any]:
    metrics = summarize_returns(acc.returns)
    return {
        "samples": acc.samples,
        "valid": acc.valid,
        "pending": acc.pending,
        "excluded": acc.excluded,
        "excluded_by_reason": dict(acc.excluded_by_reason),
        "win_rate": _round(metrics["win_rate"]),
        "avg_return": _round(metrics["avg_return"]),
        "median_return": _round(metrics["median_return"]),
        "price_basis": {"adj": acc.basis_adj, "raw": acc.basis_raw},
        "by_sentiment": {
            bucket: _sentiment_summary(by_sentiment[bucket]) for bucket in SENTIMENT_BUCKETS
        },
    }


def _sentiment_summary(acc: _PeriodAcc) -> dict[str, Any]:
    metrics = summarize_returns(acc.returns)
    return {
        "samples": acc.samples,
        "valid": acc.valid,
        "pending": acc.pending,
        "excluded": acc.excluded,
        "excluded_by_reason": dict(acc.excluded_by_reason),
        "win_rate": _round(metrics["win_rate"]),
        "avg_return": _round(metrics["avg_return"]),
        "median_return": _round(metrics["median_return"]),
        "price_basis": {"adj": acc.basis_adj, "raw": acc.basis_raw},
    }


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 6)


def _json_value(value: Any) -> Any:
    """把求值用的 Python 值转成 JSON 形状（时刻转字符串、元组转列表）。"""
    if isinstance(value, time):
        return value.strftime("%H:%M:%S")
    if isinstance(value, tuple):
        return [_json_value(item) for item in value]
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    if isinstance(value, date):
        return value.isoformat()
    return value


__all__ = [
    "EVIDENCE",
    "BacktestChunkRequest",
    "RunScreenBacktest",
    "ScreenBacktestDay",
    "ScreenBacktestMarketPort",
]
