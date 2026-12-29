"""盘中回放/日内回测用例（analysis 域 application）。

把三类可评估对象接到同一条确定性回放引擎（`analysis.domain.intraday_replay`）：

- `screen`：现有日线选股条件（复用 `parse_backtest_request` + `SqlScreenBacktestMarket`
  的批量装载与 `evaluate` 求值）——信号日 T 命中的前 `limit` 只，映射到下一交易日
  （action day）的候选池；回放区间第一天需要前一个交易日作为信号日。
- `playbook`：打法账本里的模板（`playbook` 表 template JSONB 或请求内联 template），
  只解释可表达键（sizing/止损/止盈/时间窗/触发/最大持仓…），其余键显式告警。
- `declarative`：执行参数 + `codes` 扫描池，或显式事件 `signals`（合成场景）。
- `rule`：声明式盘中策略规则（`rule_spec` + `spec_hash`，S2）。analysis 不 import
  `strategy` 域：策略实例由组合根注入的 `rule_strategy_factory(rule_spec, spec_hash)`
  构造（实现 `ReplayStrategy` 协议）。

只读：不写任何交易表、不触发真实下单。同步请求 + 超时上限 + 天数/标的/信号数预检；
返回给模型的 `fact` 是压缩摘要（逐笔/逐日/拆分 + 有上限的样本），不是巨量 JSON。
"""

from __future__ import annotations

import asyncio
from bisect import bisect_left
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Any, Final, Protocol

from app.analysis.application.run_screen_backtest import (
    BacktestChunkRequest,
    ScreenBacktestDay,
    indicator_columns,
    needed_tables,
    needs_cross_ranks,
    needs_indicators,
)
from app.analysis.domain.intraday_replay import (
    ENGINE_VERSION,
    MAX_REPLAY_CODES,
    MAX_REPLAY_DAYS,
    MAX_REPLAY_SIGNALS,
    DeclarativeStrategy,
    IntradayReplayRequest,
    ReplayConfig,
    ReplayDay,
    parse_intraday_replay_request,
    run_intraday_replay,
)
from app.analysis.domain.screen_backtest import (
    DEFAULT_BACKTEST_LIMIT,
    MAX_BACKTEST_LIMIT,
    parse_backtest_request,
)
from app.analysis.domain.screen_dsl import evaluate, sort_items
from app.shared.kernel.errors import DomainError, InvalidArgument, NotFound
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import CN_TZ, combine_cn

#: 单次同步回放的总时长上限（秒）——超时直接报错，不返回半截结果。
DEFAULT_TIMEOUT_SECONDS: Final = 60.0
#: 一次回放最多装载的「标的×交易日」数（控制事件帧总量）；超出请缩小区间/股票池。
MAX_REPLAY_SYMBOL_DAYS: Final = 200
#: 返回给模型的逐笔/逐日样本条数上限（summary 里另有 total）。
COMPACT_LIST_LIMIT: Final = 20
#: 选股候选映射到回放时，look-ahead 日历缓冲的自然日（覆盖长节假日）。
_SCREEN_CALENDAR_BUFFER_DAYS: Final = 30

EVIDENCE: Final = (
    "盘中回放（只读、不模拟真实下单）：按事件时间推进 quote_tick+quote_book 五档"
    "（缺失时显式 gap，可回退 kline_minute 5 分钟线且不伪造盘口），日线前收定涨跌停；"
    "拒单/撮合/排队/费用/账本按模拟盘同口径纯逻辑镜像（未改交易规则）。"
    "fixture/合成输入只验证引擎行为，不代表真实长期绩效。"
)


class IntradayReplayTimeout(DomainError):
    """回放超时（同步请求不会返回半截结果）。"""

    code = "replay.timeout"
    http_status = 503


class IntradayReplayMarketPort(Protocol):
    """回放数据读端口（`infrastructure.intraday_replay_repository` 实现）。"""

    async def list_trading_days(self, start_date: date, end_date: date) -> tuple[date, ...]:
        """回放候选交易日（升序，来自 `kline_daily` 的 distinct trade_date）。"""

    async def load_day(
        self,
        trade_date: date,
        codes: Sequence[str],
        *,
        minute_fallback: bool = True,
    ) -> ReplayDay:
        """装载一个交易日的帧（tick+五档；无 tick 时按需回退分钟线）、前收与证券信息。"""

    async def load_playbook_template(self, key: str) -> Mapping[str, Any] | None:
        """按 key 读 `playbook.template`；不存在/非 active 返回 None。"""


class RunIntradayReplay:
    """执行一次盘中回放/日内回测（读用例；无副作用）。"""

    def __init__(
        self,
        market: IntradayReplayMarketPort,
        *,
        screen_market: Any = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        rule_strategy_factory: Callable[[Mapping[str, Any], str], Any] | None = None,
    ) -> None:
        self._market = market
        self._screen_market = screen_market
        self._timeout_seconds = float(timeout_seconds)
        self._rule_strategy_factory = rule_strategy_factory

    async def execute(self, payload: Any) -> ToolResult:
        request = parse_intraday_replay_request(payload)
        try:
            async with asyncio.timeout(self._timeout_seconds):
                return await self._run(payload, request)
        except TimeoutError as exc:
            raise IntradayReplayTimeout(
                f"回放超过 {self._timeout_seconds:.0f}s 上限，请缩小区间/股票池或降低频率",
                detail={"timeout_seconds": self._timeout_seconds},
            ) from exc

    async def _run(self, payload: Mapping[str, Any], request: IntradayReplayRequest) -> ToolResult:
        request, extra_warnings = await self._resolve_playbook(payload, request)

        all_days = await self._market.list_trading_days(request.start_date, request.end_date)
        replay_days = tuple(
            d for d in all_days if request.start_date <= d <= request.end_date
        )

        candidates_by_day: dict[date, tuple[str, ...]] = {}
        if request.strategy.kind == "screen":
            candidates_by_day = await self._screen_candidates(request, replay_days)
            codes = tuple(sorted({c for cs in candidates_by_day.values() for c in cs}))
            if not codes:
                extra_warnings.append(
                    {
                        "code": "screen.no_candidates",
                        "message": "选股条件在回放区间的信号日没有命中任何候选，未产生可回放标的",
                    }
                )
        else:
            codes = request.codes
            for sig in request.strategy.signals:
                if sig.code not in codes:
                    codes = (*codes, sig.code)

        if not replay_days:
            raise InvalidArgument(
                f"{request.start_date} ~ {request.end_date} 没有可回放的交易日"
                "（交易日历来自 kline_daily 的交易日；当天未收盘的日线不在内）",
                code="replay.no_trading_days",
                detail={
                    "start_date": request.start_date.isoformat(),
                    "end_date": request.end_date.isoformat(),
                },
            )

        symbol_days = len(codes) * len(replay_days)
        if symbol_days > MAX_REPLAY_SYMBOL_DAYS:
            raise InvalidArgument(
                f"回放规模 {len(codes)} 标的 × {len(replay_days)} 交易日 = {symbol_days} "
                f"超过上限 {MAX_REPLAY_SYMBOL_DAYS}；请缩小区间、股票池或选股 limit",
                code="replay.too_large",
                detail={
                    "symbols": len(codes),
                    "trading_days": len(replay_days),
                    "symbol_days": symbol_days,
                    "max_symbol_days": MAX_REPLAY_SYMBOL_DAYS,
                },
            )

        days: list[ReplayDay] = []
        for trade_date in replay_days:
            days.append(await self._market.load_day(trade_date, codes, minute_fallback=True))

        universe = tuple(dict.fromkeys(codes))
        config: ReplayConfig = replace(request.config, universe=universe)
        spec = request.strategy
        if spec.kind == "rule":
            if self._rule_strategy_factory is None:
                raise InvalidArgument(
                    "rule 策略回放未装配策略工厂（rule_strategy_factory）",
                    code="replay.strategy_unavailable",
                )
            if spec.rule_spec is None or not spec.spec_hash:
                raise InvalidArgument(
                    "rule 策略缺少 strategy.rule_spec 或 strategy.spec_hash",
                    code="replay.invalid_request",
                )
            strategy = self._rule_strategy_factory(dict(spec.rule_spec), spec.spec_hash)
            extra_warnings.extend(getattr(strategy, "replay_warnings", list)())
        else:
            strategy = DeclarativeStrategy(
                name=spec.name,
                params=spec.params,
                universe_codes=universe,
                candidates_by_day=candidates_by_day,
                signals=spec.signals,
                kind=spec.kind,
                synthetic=spec.synthetic,
                playbook_key=spec.playbook_key,
                unsupported_template_keys=spec.unsupported_template_keys,
            )
        full = run_intraday_replay(
            days,
            strategy,
            config,
            source="db:quote_tick+quote_book",
            snapshot_id=request.snapshot_id,
            data_method="db",
        )
        self._decorate(full, spec.unsupported_template_keys, extra_warnings, request)
        fact = _compact_result(full)
        as_of = _resolve_as_of(full, request)
        return ok(fact, evidence=EVIDENCE, as_of=as_of)

    # ------------------------------------------------------------------
    # playbook 模板解析（key → playbook.template → 重新解析参数）
    # ------------------------------------------------------------------
    async def _resolve_playbook(
        self, payload: Mapping[str, Any], request: IntradayReplayRequest
    ) -> tuple[IntradayReplayRequest, list[dict[str, str]]]:
        spec = request.strategy
        if spec.kind != "playbook" or spec.playbook_template is not None or not spec.playbook_key:
            return request, []
        template = await self._market.load_playbook_template(spec.playbook_key)
        if template is None:
            raise NotFound(
                f"未找到可用打法 {spec.playbook_key}",
                code="replay.playbook_not_found",
                detail={"playbook_key": spec.playbook_key},
            )
        raw_strategy = dict(payload.get("strategy") or {})
        raw_strategy["template"] = dict(template)
        raw = dict(payload)
        raw["strategy"] = raw_strategy
        reparsed = parse_intraday_replay_request(raw)
        return reparsed, []

    # ------------------------------------------------------------------
    # 选股信号日 → 次日 action day 候选
    # ------------------------------------------------------------------
    async def _screen_candidates(
        self, request: IntradayReplayRequest, replay_days: tuple[date, ...]
    ) -> dict[date, tuple[str, ...]]:
        if not replay_days:
            return {}
        if self._screen_market is None:
            raise RuntimeError("screen 策略需要注入 screen_market 读适配器")
        empty = {d: () for d in replay_days}
        calendar = await self._screen_market.calendar(
            replay_days[0] - timedelta(days=_SCREEN_CALENDAR_BUFFER_DAYS),
            replay_days[-1] + timedelta(days=_SCREEN_CALENDAR_BUFFER_DAYS),
        )
        calendar = tuple(sorted(calendar))
        if not calendar:
            return empty

        sig_for_action: dict[date, date] = {}
        for action_day in replay_days:
            idx = bisect_left(calendar, action_day)
            if idx < len(calendar) and calendar[idx] == action_day and idx > 0:
                sig_for_action[action_day] = calendar[idx - 1]
        signal_dates = tuple(dict.fromkeys(sig_for_action.values()))
        if not signal_dates:
            return empty

        screen_payload = dict(request.strategy.screen_payload or {})
        limit_raw = screen_payload.get("limit")
        limit = DEFAULT_BACKTEST_LIMIT if limit_raw is None else max(1, int(limit_raw))
        limit = min(limit, MAX_BACKTEST_LIMIT, MAX_REPLAY_SIGNALS)
        screen_codes = request.codes or None
        if screen_payload.get("codes") is not None:
            declared = tuple(str(c) for c in (screen_payload.get("codes") or ()))
            screen_codes = (
                tuple(sorted(set(declared) & set(request.codes))) if request.codes else declared
            )
        body: dict[str, Any] = {
            "start_date": min(signal_dates).isoformat(),
            "end_date": max(signal_dates).isoformat(),
            "forward_days": [2],
            "limit": limit,
            "offset": 0,
            "sample_limit": 0,
        }
        if screen_payload.get("where") is not None:
            body["where"] = screen_payload["where"]
        if screen_payload.get("order_by") is not None:
            body["order_by"] = screen_payload["order_by"]
        if screen_codes is not None:
            body["codes"] = list(screen_codes)
        screen_req = parse_backtest_request(body)

        query_fields = screen_req.query_fields
        chunk = BacktestChunkRequest(
            signal_dates=signal_dates,
            calendar=calendar,
            forward_days=screen_req.forward_days,
            needed_tables=needed_tables(query_fields),
            needs_indicators=needs_indicators(query_fields),
            needs_cross_ranks=needs_cross_ranks(query_fields),
            indicator_columns=indicator_columns(query_fields),
            codes=screen_req.codes,
        )
        loaded: list[ScreenBacktestDay | None] = await self._screen_market.load_chunk(chunk)
        by_signal: dict[date, tuple[str, ...]] = {}
        for sig_day, day in zip(signal_dates, loaded, strict=False):
            if day is None:
                continue
            matched = [row for row in day.universe.rows if evaluate(screen_req.where, row) is True]
            ordered = sort_items(matched, screen_req.order_by)
            picked: list[str] = []
            for row in ordered[: screen_req.limit]:
                code = str(row.get("code") or "")
                if code and code not in picked:
                    picked.append(code)
            by_signal[sig_day] = tuple(picked)

        out = dict(empty)
        for action_day, sig_day in sig_for_action.items():
            out[action_day] = by_signal.get(sig_day, ())
        return out

    # ------------------------------------------------------------------
    # 告警/结论装饰（不改引擎指标，只追加输入层信息）
    # ------------------------------------------------------------------
    def _decorate(
        self,
        full: dict[str, Any],
        unsupported_template_keys: tuple[str, ...],
        extra_warnings: list[dict[str, str]],
        request: IntradayReplayRequest,
    ) -> None:
        summary = full.get("summary")
        if not isinstance(summary, dict):
            return
        warnings: list[dict[str, str]] = list(summary.get("warnings") or [])
        if unsupported_template_keys:
            warnings.append(
                {
                    "code": "playbook.unsupported_template_keys",
                    "message": "打法模板含无法自动解释的键（已忽略，请人工核对语义）："
                    + ", ".join(unsupported_template_keys),
                }
            )
        warnings.extend(extra_warnings)
        seen: set[tuple[str, str]] = set()
        deduped: list[dict[str, str]] = []
        for w in warnings:
            key = (str(w.get("code")), str(w.get("message")))
            if key in seen:
                continue
            seen.add(key)
            deduped.append(w)
        summary["warnings"] = deduped
        if unsupported_template_keys or any(
            w["code"] == "screen.no_candidates" for w in extra_warnings
        ):
            summary["conclusion_allowed"] = False
            note = str(summary.get("conclusion_note") or "")
            reasons = []
            if unsupported_template_keys:
                reasons.append("打法模板有未解释键")
            if any(w["code"] == "screen.no_candidates" for w in extra_warnings):
                reasons.append("选股无候选")
            if reasons:
                summary["conclusion_note"] = (
                    (note + "；" if note else "不可作为结论：") + "、".join(reasons)
                )


def _resolve_as_of(full: Mapping[str, Any], request: IntradayReplayRequest) -> datetime:
    input_block = full.get("input") or {}
    rng = input_block.get("ingested_at_range") or [None, None]
    raw = rng[1] if isinstance(rng, Sequence) and len(rng) >= 2 else None
    if isinstance(raw, str):
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=CN_TZ)
            return dt.astimezone(CN_TZ)
        except ValueError:
            pass
    dates = input_block.get("trade_dates") or []
    last_day = date.fromisoformat(dates[-1]) if dates else request.end_date
    return combine_cn(last_day, time(15, 30))


def _compact_result(full: dict[str, Any]) -> dict[str, Any]:
    def _bounded(key: str) -> tuple[list[Any], int, bool]:
        items = list(full.get(key) or [])
        total = len(items)
        return items[:COMPACT_LIST_LIMIT], total, total > COMPACT_LIST_LIMIT

    closed_trades, closed_total, closed_cut = _bounded("closed_trades")
    fills, fills_total, fills_cut = _bounded("fills")
    orders, orders_total, orders_cut = _bounded("orders")
    rejections, rejections_total, rejections_cut = _bounded("rejections")
    gaps_block = full.get("gaps") or {}
    gap_counts = gaps_block.get("counts") or {}
    sample_gap_events = gaps_block.get("sample") or gaps_block.get("events") or []
    gap_events = list(sample_gap_events)[:COMPACT_LIST_LIMIT]
    gap_events_truncated = len(sample_gap_events) > COMPACT_LIST_LIMIT
    truncated = {
        "closed_trades": closed_cut,
        "fills": fills_cut,
        "orders": orders_cut,
        "rejections": rejections_cut,
        "gap_events": gap_events_truncated,
        "lists_truncated_to": COMPACT_LIST_LIMIT,
    }
    fact: dict[str, Any] = {
        "schema_version": full.get("schema_version"),
        "engine_version": ENGINE_VERSION,
        "input": full.get("input"),
        "strategy": full.get("strategy"),
        "config": full.get("config"),
        "summary": full.get("summary"),
        "metrics_by": full.get("metrics_by"),
        "daily": full.get("daily"),
        "data_quality": full.get("data_quality"),
        "closed_trades": closed_trades,
        "closed_trades_total": closed_total,
        "fills": fills,
        "fills_total": fills_total,
        "orders": orders,
        "orders_total": orders_total,
        "rejections": rejections,
        "rejections_total": rejections_total,
        "rejection_counts": (full.get("summary") or {}).get("rejection_counts") or {},
        "gaps": {
            "counts": gap_counts,
            "events": gap_events,
            "events_total": len(sample_gap_events),
            "note": "gaps 缺失/拒因显式列出，不填 0；完整事件见服务端日志/引擎结果",
        },
        "truncated": truncated,
        "limits": full.get("limits")
        or {
            "max_replay_days": MAX_REPLAY_DAYS,
            "max_replay_codes": MAX_REPLAY_CODES,
            "max_replay_signals": MAX_REPLAY_SIGNALS,
            "max_symbol_days": MAX_REPLAY_SYMBOL_DAYS,
            "compact_list_limit": COMPACT_LIST_LIMIT,
            "timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
        },
    }
    return fact
