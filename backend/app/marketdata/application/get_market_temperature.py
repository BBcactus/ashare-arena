"""盘中市场温度、情绪与微观结构特征快照用例（item 633）。

三个只读查询，复用既有行情/情绪/封单/板块用例，不现场打新源、不改采集开关：

- :class:`GetMarketTemperature`：市场概览——赚钱效应（涨跌停/连板梯队/晋级率/
  炸板率/昨日涨停溢价）、封板质量（封单比/封单成交比/开板/首封时间/最新封单快照）、
  板块联动（最强/涨停最多板块、扩散比）、成交额变化（``sector_flow_tick`` 两日同时刻对比），
  并用透明权重折成 0–100 温度分与规则化阶段标签（只描述与检索，不约束交易、不自动下单）。
- :class:`GetStockTemperature`：个股微观结构——VWAP 偏离、30s/60s 动量、量比与量增、
  价量背离、五档失衡/委比、涨停封单变化、窗口高低回撤；样本优先取进程内
  ``quote_stream`` ring（3s），缺失时回退本地 ``quote_tick``/``quote_book``（30s 快照）。
- :class:`GetSectorTemperature`：板块温度——相对同 kind 板块的强弱名次、成分涨停家数/
  连板龙头与跟随梯队、成分覆盖。

统一约定：
- 只读：不写库、不产生事件、不发审计；缺数据写 ``gaps`` / ``status``，**不补 0、不编造**；
- 任何子块异常都降级为不可用 + gap（结构化日志），不让整个聚合查询失败；
- ``status`` 取值 ``ok / partial / stale / not_available``；
- 规则口径全部集中在 :mod:`app.marketdata.domain.market_temperature`，版本
  ``TEMPERATURE_RULE_VERSION``。时间语义：当前三用例只提供**实时快照**，不做历史时点
  回放；``now`` 仅用于时钟注入/``as_of``/测试——概览与板块复用的情绪、涨停池、
  封单快照、板块榜、成交额 capture 均取各自最新截面，不吃 ``now`` 做历史过滤（历史
  回放待后续统一 as-of 接口）；仅个股微观纯函数按 ``now`` 严格剔除 ``ts > now`` 的
  未来样本。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from app.marketdata.application.board_history import GetSealDay
from app.marketdata.application.emotion import GetEmotion
from app.marketdata.application.get_snapshot import GetZtPool
from app.marketdata.application.relative_strength import GetRelativeStrength
from app.marketdata.application.sector_view import GetSectorBoard
from app.marketdata.domain.market_temperature import (
    MICRO_MAX_POINTS,
    MICRO_STALE_AFTER_SECONDS,
    TEMPERATURE_RULE_VERSION,
    TempBook,
    TempTick,
    build_market_temperature,
    build_sector_linkage,
    compute_microstructure,
    median_clock,
    render_market_summary,
    render_sector_summary,
    render_stock_summary,
    temperature_payload_status,
)
from app.marketdata.domain.models import DepthLevel
from app.marketdata.domain.quote_stream import QuoteStreamRing, RingEntry
from app.marketdata.domain.trading_days import is_trading_day, previous_trading_day
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import (
    combine_cn,
    is_continuous_trading,
    now_cn,
    to_beijing_iso,
    to_cn,
    trade_date_of,
)
from app.shared.kernel.trading_rules import normalize_code

logger = logging.getLogger(__name__)

RepoScope = Callable[[], AbstractAsyncContextManager[Any]]

OVERVIEW_SUMMARY_MAX_CHARS = 800
STOCK_SUMMARY_MAX_CHARS = 400
SECTOR_SUMMARY_MAX_CHARS = 400
STOCK_WINDOW_DEFAULT_SECONDS = 180
STOCK_WINDOW_MIN_SECONDS = 30
STOCK_WINDOW_MAX_SECONDS = 900
STOCK_MAX_POINTS = MICRO_MAX_POINTS
#: 本地 quote_tick/quote_book 回退窗口（秒，>= 3×window 且不少于 30 分钟）
DB_FALLBACK_LOOKBACK_SECONDS = 1800
LADDER_STOCKS_PER_LEVEL = 3
HOTTEST_BOARDS = 5
#: sector_flow_tick 每 2 分钟一拍；超过 5 分钟视为陈旧
TURNOVER_STALE_AFTER_SECONDS = 300.0
OVERVIEW_SECTIONS: tuple[str, ...] = (
    "money_effect",
    "seal_quality",
    "sector_linkage",
    "turnover",
)
SECTOR_KINDS: tuple[str, ...] = ("industry", "concept")

_OVERVIEW_EVIDENCE = (
    "本地库（emotion_daily / seal_snapshot / sector_daily·sector_flow_daily·sector_flow_tick）"
    "+ 复用 emotion/pool/seal/sector_board 用例；温度分与阶段标签为描述性规则（mt-1），不约束交易"
)
_STOCK_EVIDENCE = (
    "进程内 quote_stream ring（3s，需 quote_stream_enabled）或本地 quote_tick/quote_book"
    "（30s 快照）回退；公式见 domain.market_temperature（mt-1）"
)
_SECTOR_EVIDENCE = (
    "本地库 sector_meta / sector_member / 涨停池 + sector_board"
    "（sector_flow_tick 盘中或 sector_daily 收盘）+ emotion 梯队；只查库"
)


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _mean(values: Sequence[float]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def _dedupe(codes: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for code in codes:
        if code and code not in seen:
            seen.add(code)
            out.append(code)
    return out


def _as_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return to_cn(value)
    return None


def _depth_levels(raw_levels: Any) -> tuple[DepthLevel, ...]:
    if not isinstance(raw_levels, (list, tuple)):
        return ()
    levels: list[DepthLevel] = []
    for item in raw_levels:
        if isinstance(item, Mapping):
            price = _dec(item.get("price"))
            qty = item.get("qty", item.get("volume"))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            price = _dec(item[0])
            qty = item[1]
        else:
            continue
        try:
            qty_int = int(qty)
        except (TypeError, ValueError):
            continue
        if price is None or price <= 0 or qty_int <= 0:
            continue
        levels.append(DepthLevel(price=price, qty=qty_int))
    return tuple(levels)


def _money_effect_section(result: ToolResult | None) -> dict[str, Any]:
    """把 ``GetEmotion`` 的 fact 摘成赚钱效应子块；缺失写 gaps 不补 0。"""
    fact = result.fact if result is not None and result.ok else None
    if not isinstance(fact, Mapping):
        reason = (result.gap if result is not None else None) or "emotion.unavailable"
        return {"available": False, "reason": reason, "gaps": ["money_effect.unavailable"]}
    gaps: list[str] = []
    if fact.get("promote_rate") is None:
        gaps.append("money_effect.promote_rate_missing")
    if fact.get("premium_avg") is None:
        gaps.append("money_effect.premium_missing")
    ladder: list[dict[str, Any]] = []
    for level in fact.get("ladder") or []:
        if not isinstance(level, Mapping):
            continue
        days = int(level.get("days") or 1)
        stocks: list[dict[str, Any]] = []
        for stock in (level.get("stocks") or [])[:LADDER_STOCKS_PER_LEVEL]:
            if not isinstance(stock, Mapping):
                continue
            stocks.append(
                {
                    "code": stock.get("code"),
                    "name": stock.get("name"),
                    "price": _num(stock.get("price")),
                    "change_pct": _num(stock.get("change_pct")),
                    "seal_ratio": _num(stock.get("seal_ratio")),
                    "first_limit_time": stock.get("first_limit_time"),
                }
            )
        ladder.append(
            {
                "days": days,
                "label": level.get("label") or ("首板" if days <= 1 else f"{days}板"),
                "count": level.get("count"),
                "stocks": stocks,
            }
        )
    metrics = fact.get("metrics")
    return {
        "available": True,
        "trade_date": fact.get("trade_date"),
        "zt_count": fact.get("zt_count"),
        "zb_count": fact.get("zb_count"),
        "dt_count": fact.get("dt_count"),
        "max_board": fact.get("max_board"),
        "zb_rate": _num(fact.get("zb_rate")),
        "promote_rate": _num(fact.get("promote_rate")),
        "premium_avg": _num(fact.get("premium_avg")),
        "sentiment": fact.get("sentiment"),
        "metrics": dict(metrics) if isinstance(metrics, Mapping) else {},
        "weather": list(fact.get("weather") or []),
        "ladder": ladder,
        "warnings": list(fact.get("warnings") or []),
        "gaps": gaps,
        "source": "GetEmotion（涨停/炸板/跌停三池 + 前日 emotion_daily + 昨日涨停现价溢价）",
    }


def _change_sort_key(row: Any) -> float:
    value = _num(row.get("change_pct"))
    return value if value is not None else -1e9


def _hottest_sort_key(row: Any) -> tuple[float, float, float]:
    zt = _num(row.get("zt_count"))
    change = _num(row.get("change_pct"))
    share = _num(row.get("share"))
    return (
        zt if zt is not None else 0.0,
        change if change is not None else 0.0,
        share if share is not None else 0.0,
    )


def _combine_linkage(by_kind: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """把 industry / concept 两份联动子块合成一份顶层联动（summary 只读顶层）。"""
    industry = by_kind.get("industry") or {}
    concept = by_kind.get("concept") or {}
    available = bool(industry.get("available") or concept.get("available"))
    gaps: list[str] = []
    for kind in SECTOR_KINDS:
        for gap in (by_kind.get(kind) or {}).get("gaps") or []:
            if gap not in gaps:
                gaps.append(str(gap))
    strongest = sorted(
        list(industry.get("strongest") or []) + list(concept.get("strongest") or []),
        key=_change_sort_key,
        reverse=True,
    )[:HOTTEST_BOARDS]
    hottest = sorted(
        list(industry.get("hottest") or []) + list(concept.get("hottest") or []),
        key=_hottest_sort_key,
        reverse=True,
    )[:HOTTEST_BOARDS]
    stale_flags = [
        bool((by_kind.get(kind) or {}).get("stale"))
        for kind in SECTOR_KINDS
        if (by_kind.get(kind) or {}).get("available")
    ]
    board_count = sum(
        int((by_kind.get(kind) or {}).get("board_count") or 0) for kind in SECTOR_KINDS
    )
    quoted_count = sum(
        int((by_kind.get(kind) or {}).get("quoted_count") or 0) for kind in SECTOR_KINDS
    )
    zt_board_count = sum(
        int((by_kind.get(kind) or {}).get("zt_board_count") or 0) for kind in SECTOR_KINDS
    )
    return {
        "available": available,
        "kind": "industry+concept",
        "trade_date": (
            industry.get("trade_date") if industry.get("available") else concept.get("trade_date")
        ),
        "stale": any(stale_flags) if stale_flags else None,
        "data_source": (
            industry.get("data_source") or concept.get("data_source") if available else None
        ),
        "source": industry.get("source") or concept.get("source") if available else None,
        "captured_at": (
            industry.get("captured_at") or concept.get("captured_at") if available else None
        ),
        "as_of": industry.get("as_of") or concept.get("as_of") if available else None,
        "board_count": board_count,
        "quoted_count": quoted_count,
        "zt_board_count": zt_board_count,
        "diffusion_ratio": round(zt_board_count / quoted_count, 4) if quoted_count else None,
        "up_ratio": industry.get("up_ratio")
        if industry.get("up_ratio") is not None
        else concept.get("up_ratio"),
        "main_net_positive_ratio": industry.get("main_net_positive_ratio")
        if industry.get("main_net_positive_ratio") is not None
        else concept.get("main_net_positive_ratio"),
        "max_change_pct": _num((strongest[0] or {}).get("change_pct")) if strongest else None,
        "strongest": strongest,
        "hottest": hottest,
        "gaps": gaps,
        "by_kind": {
            kind: dict(by_kind.get(kind) or {"available": False, "strongest": [], "hottest": []})
            for kind in SECTOR_KINDS
        },
    }


def _ring_today_entries(
    ring: QuoteStreamRing, code: str, moment: datetime, today: date
) -> tuple[RingEntry, ...]:
    try:
        entries = ring.series(code)
    except Exception:
        logger.warning("market_temperature: ring 读取失败 code=%s", code, exc_info=True)
        return ()
    out: list[RingEntry] = []
    for entry in entries:
        tick_ts = to_cn(entry.tick.as_of) if entry.tick is not None else None
        book_ts = to_cn(entry.book.as_of) if entry.book is not None else None
        ts = tick_ts or book_ts or to_cn(entry.ts)
        if trade_date_of(ts) != today or ts > moment:
            continue
        out.append(entry)
    return tuple(out)


def _samples_from_ring(
    entries: Sequence[RingEntry], today: date, moment: datetime
) -> tuple[list[TempTick], list[TempBook]]:
    ticks: list[TempTick] = []
    books: list[TempBook] = []
    for entry in entries:
        tick = entry.tick
        if tick is not None:
            ts = to_cn(tick.as_of)
            price = _dec(tick.price)
            if trade_date_of(ts) == today and ts <= moment and price is not None and price > 0:
                ticks.append(
                    TempTick(
                        ts=ts,
                        price=price,
                        change_pct=_dec(tick.change_pct),
                        volume=int(tick.volume or 0),
                        amount=_dec(tick.amount) or Decimal(0),
                        limit_up=_dec(tick.limit_up),
                    )
                )
        book = entry.book
        if book is not None:
            ts = to_cn(book.as_of)
            if trade_date_of(ts) == today and ts <= moment:
                books.append(
                    TempBook(ts=ts, bids=tuple(book.bids or ()), asks=tuple(book.asks or ()))
                )
    return ticks, books


def _ticks_from_db(rows: Sequence[Mapping[str, Any]]) -> list[TempTick]:
    ticks: list[TempTick] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        ts = _as_dt(row.get("ts"))
        price = _dec(row.get("price"))
        if ts is None or price is None or price <= 0:
            continue
        ticks.append(
            TempTick(
                ts=ts,
                price=price,
                change_pct=_dec(row.get("change_pct")),
                volume=int(row.get("volume") or 0),
                amount=_dec(row.get("amount")) or Decimal(0),
                limit_up=None,
            )
        )
    return ticks


def _books_from_db(rows: Sequence[Mapping[str, Any]]) -> list[TempBook]:
    books: list[TempBook] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        ts = _as_dt(row.get("ts"))
        if ts is None:
            continue
        books.append(
            TempBook(
                ts=ts,
                bids=_depth_levels(row.get("bids")),
                asks=_depth_levels(row.get("asks")),
            )
        )
    return books


def _relative_section(result: ToolResult | None) -> dict[str, Any]:
    fact = result.fact if result is not None and result.ok else None
    if not isinstance(fact, Mapping):
        return {
            "available": False,
            "gap": (result.gap if result is not None else None) or "relative_strength.unavailable",
        }
    return {
        "available": True,
        "rs": _num(fact.get("rs")),
        "rs_percentile": _num(fact.get("rs_percentile")),
        "rank": fact.get("rank"),
        "population": fact.get("population"),
        "window": fact.get("window"),
        "benchmark": fact.get("benchmark"),
        "benchmark_label": fact.get("benchmark_label"),
        "stock_return": _num(fact.get("stock_return")),
        "benchmark_return": _num(fact.get("benchmark_return")),
        "trade_date": fact.get("trade_date"),
        "anchor_date": fact.get("anchor_date"),
        "stale": fact.get("stale"),
        "realtime": fact.get("realtime"),
    }


class GetMarketTemperature:
    """市场温度概览快照：赚钱效应 + 封板质量 + 板块联动 + 成交额变化 → 温度分/阶段。"""

    def __init__(
        self,
        *,
        emotion: GetEmotion,
        zt_pool: GetZtPool,
        seal_day: GetSealDay,
        sector_board: GetSectorBoard,
        repo_scope: RepoScope,
        calendar: Any | None = None,
        clock: Callable[[], datetime] = now_cn,
        summary_max_chars: int = OVERVIEW_SUMMARY_MAX_CHARS,
    ) -> None:
        self._emotion = emotion
        self._zt_pool = zt_pool
        self._seal_day = seal_day
        self._sector_board = sector_board
        self._repo_scope = repo_scope
        self._calendar = calendar
        self._clock = clock
        self._summary_max_chars = summary_max_chars

    async def execute(self, *, now: datetime | None = None) -> ToolResult:
        moment = to_cn(now or self._clock())
        today = trade_date_of(moment)

        emotion_result: ToolResult | None
        try:
            emotion_result = await self._emotion.execute(now=moment)
        except Exception as exc:
            logger.exception("market_temperature: emotion 查询失败")
            emotion_result = ToolResult.missing(f"money_effect.error: {exc}", as_of=moment)
        money_effect = _money_effect_section(emotion_result)

        seal_quality = await self._seal_quality_section(moment, today)
        by_kind: dict[str, dict[str, Any]] = {}
        for kind in SECTOR_KINDS:
            by_kind[kind] = await self._linkage_for_kind(kind, moment)
        sector_linkage = _combine_linkage(by_kind)
        turnover = await self._turnover_section(moment, today)

        temperature = build_market_temperature(
            money_effect=money_effect,
            seal_quality=seal_quality,
            sector_linkage=sector_linkage,
        )
        available = {
            "money_effect": bool(money_effect.get("available")),
            "seal_quality": bool(seal_quality.get("available")),
            "sector_linkage": bool(sector_linkage.get("available")),
            "turnover": bool(turnover.get("available")),
        }
        stale = any(
            (
                bool(turnover.get("stale")),
                bool((seal_quality.get("snapshot") or {}).get("stale")),
                bool(sector_linkage.get("stale")) if sector_linkage.get("available") else False,
            )
        )
        status, unavailable_sections = temperature_payload_status(
            requested=OVERVIEW_SECTIONS, available=available, stale=stale
        )
        gaps = _dedupe(
            list(money_effect.get("gaps") or [])
            + list(seal_quality.get("gaps") or [])
            + list(sector_linkage.get("gaps") or [])
            + list(turnover.get("gaps") or [])
        )
        payload: dict[str, Any] = {
            "trade_date": today.isoformat(),
            "status": status,
            "rule_version": TEMPERATURE_RULE_VERSION,
            "display_only": True,
            "context": {
                "is_trading_day": is_trading_day(today),
                "is_continuous_trading": is_continuous_trading(moment),
                "now": to_beijing_iso(moment),
            },
            "money_effect": money_effect,
            "seal_quality": seal_quality,
            "sector_linkage": sector_linkage,
            "turnover": turnover,
            "temperature": temperature,
            "gaps": gaps,
            "unavailable_sections": unavailable_sections,
            "limits": {
                "ladder_stocks_per_level": LADDER_STOCKS_PER_LEVEL,
                "hottest_boards": HOTTEST_BOARDS,
                "summary_max_chars": self._summary_max_chars,
            },
        }
        payload["summary"] = render_market_summary(payload, max_chars=self._summary_max_chars)
        notes = [
            "规则化阶段标签只作描述与检索，不是交易指令，也不会触发下单",
            "缺失分项不补 0：按可用分项权重归一并写 gaps；status=not_available/partial/stale",
        ]
        return ToolResult.ok_result(payload, evidence=_OVERVIEW_EVIDENCE, as_of=moment, notes=notes)

    async def _seal_quality_section(self, moment: datetime, today: date) -> dict[str, Any]:
        gaps: list[str] = []
        snapshot, snapshot_gap = await self._open_snapshot(today)
        if snapshot_gap:
            gaps.append(snapshot_gap)

        pool_result: ToolResult | None
        try:
            pool_result = await self._zt_pool.execute(now=moment)
        except Exception:
            logger.exception("market_temperature: zt_pool 查询失败")
            pool_result = None
        fact = pool_result.fact if pool_result is not None and pool_result.ok else None
        if not isinstance(fact, Mapping):
            gaps.append("seal_quality.zt_pool_unavailable")
            return {
                "available": snapshot is not None,
                "trade_date": today.isoformat(),
                "is_final": None,
                "sample_count": 0,
                "seal_ratio_avg": None,
                "seal_to_amount_avg": None,
                "opened_count": None,
                "opened_ratio": None,
                "first_seal_median": None,
                "snapshot": snapshot,
                "coverage": {"total": 0, "seal_ratio_quoted": 0, "amount_quoted": 0},
                "gaps": gaps,
                "source": "seal_snapshot（最新 5 时点）；当日涨停池不可用",
            }

        stocks = [stock for stock in (fact.get("stocks") or []) if isinstance(stock, Mapping)]
        ratios = [value for stock in stocks if (value := _num(stock.get("seal_ratio"))) is not None]
        seal_to_amount: list[float] = []
        for stock in stocks:
            seal_amount = _num(stock.get("seal_amount"))
            amount = _num(stock.get("amount"))
            if seal_amount is not None and amount is not None and amount > 0:
                seal_to_amount.append(seal_amount / amount)
        sample = len(stocks)
        opened_count = sum(1 for stock in stocks if int(stock.get("break_count") or 0) > 0)
        first_times = [
            stock.get("first_limit_time") for stock in stocks if stock.get("first_limit_time")
        ]
        first_median = median_clock(first_times)
        if sample and not ratios:
            gaps.append("seal_quality.seal_ratio_missing")
        if sample and not seal_to_amount:
            gaps.append("seal_quality.seal_to_amount_missing")
        if first_median is None:
            gaps.append("seal_quality.first_seal_missing")
        if snapshot is None and "seal_quality.snapshot_unavailable" not in gaps:
            gaps.append("seal_quality.snapshot_unavailable")
        return {
            "available": sample > 0 or snapshot is not None,
            "trade_date": fact.get("trade_date") or today.isoformat(),
            "is_final": fact.get("is_final"),
            "sample_count": sample,
            "seal_ratio_avg": _mean(ratios),
            "seal_to_amount_avg": _mean(seal_to_amount),
            "opened_count": opened_count,
            "opened_ratio": round(opened_count / sample, 4) if sample else None,
            "first_seal_median": first_median,
            "snapshot": snapshot,
            "coverage": {
                "total": sample,
                "seal_ratio_quoted": len(ratios),
                "amount_quoted": len(seal_to_amount),
            },
            "gaps": gaps,
            "source": "GetZtPool 当日涨停股（seal_ratio/amount/break_count/first_limit_time）"
            " + seal_snapshot 5 时点",
        }

    async def _open_snapshot(self, today: date) -> tuple[dict[str, Any] | None, str | None]:
        try:
            result = await self._seal_day.execute()
        except Exception:
            logger.exception("market_temperature: seal_day 查询失败")
            return None, "seal_quality.snapshot_error"
        fact = result.fact if result.ok and isinstance(result.fact, Mapping) else None
        if fact is None:
            return None, "seal_quality.snapshot_unavailable"
        slots = list(fact.get("slots") or [])
        if not slots or not isinstance(slots[-1], Mapping):
            return None, "seal_quality.snapshot_unavailable"
        latest = slots[-1]
        top: list[dict[str, Any]] = []
        for row in (fact.get("top") or [])[:3]:
            if not isinstance(row, Mapping):
                continue
            top.append(
                {
                    "code": row.get("code"),
                    "name": row.get("name"),
                    "seal_amount": row.get("seal_amount"),
                    "seal_ratio": row.get("seal_ratio"),
                    "board_count": row.get("board_count"),
                }
            )
        day_text = fact.get("trade_date")
        return (
            {
                "trade_date": day_text,
                "slot": latest.get("slot"),
                "count": latest.get("count"),
                "seal_amount": latest.get("seal_amount"),
                "avg_seal_ratio": latest.get("avg_seal_ratio"),
                "late": latest.get("late"),
                "stale": str(day_text) != today.isoformat() if day_text else None,
                "top": top,
            },
            None,
        )

    async def _linkage_for_kind(self, kind: str, moment: datetime) -> dict[str, Any]:
        try:
            result = await self._sector_board.execute(kind=kind, sort="change", now=moment)
        except Exception:
            logger.exception("market_temperature: sector_board 查询失败 kind=%s", kind)
            return {
                "available": False,
                "kind": kind,
                "strongest": [],
                "hottest": [],
                "reason": f"{kind}.error",
                "gaps": [f"sector_linkage.{kind}_unavailable"],
            }
        fact = result.fact if result.ok and isinstance(result.fact, Mapping) else None
        if fact is None:
            return {
                "available": False,
                "kind": kind,
                "strongest": [],
                "hottest": [],
                "reason": result.gap or f"sector_board.{kind}_unavailable",
                "gaps": [f"sector_linkage.{kind}_unavailable"],
            }
        coverage = fact.get("coverage")
        linkage = build_sector_linkage(
            boards=fact.get("boards") or [],
            kind=kind,
            trade_date=fact.get("trade_date"),
            stale=fact.get("stale"),
            data_source=fact.get("data_source"),
            source=fact.get("source"),
            captured_at=fact.get("captured_at"),
            flow_missing_count=int(fact.get("flow_missing_count") or 0),
            coverage=coverage if isinstance(coverage, Mapping) else None,
            top_n=HOTTEST_BOARDS,
        )
        linkage["as_of"] = to_beijing_iso(result.as_of) if result.as_of else None
        if not linkage["available"]:
            linkage["gaps"].append(f"sector_linkage.{kind}_unavailable")
        return linkage

    async def _previous_day(self, today: date) -> date | None:
        if self._calendar is not None:
            try:
                calendar = await self._calendar.get_calendar()
                return calendar.prev_trading_day(today)
            except Exception:
                logger.warning(
                    "market_temperature: 交易日历上一交易日不可用，回落内置日历", exc_info=True
                )
        try:
            return previous_trading_day(today)
        except ValueError:
            logger.warning("market_temperature: 内置休市表找不到上一交易日", exc_info=True)
            return None

    async def _turnover_section(self, moment: datetime, today: date) -> dict[str, Any]:
        captured_at: datetime | None = None
        amount: float | None = None
        code_count = 0
        try:
            async with self._repo_scope() as repo:
                captured_at = await repo.latest_sector_flow_capture(trade_date=today)
                if captured_at is not None:
                    amount, code_count = await repo.sector_flow_tick_turnover(
                        captured_at=captured_at
                    )
        except Exception:
            logger.exception("market_temperature: 成交额查询失败")
            return {
                "available": False,
                "trade_date": today.isoformat(),
                "reason": "turnover.lookup_error",
                "gaps": ["turnover.unavailable"],
            }
        if captured_at is None or amount is None:
            return {
                "available": False,
                "trade_date": today.isoformat(),
                "reason": "turnover.no_capture",
                "gaps": ["turnover.capture_unavailable"],
            }
        amount = float(amount)
        captured_at = to_cn(captured_at)
        prev_day = await self._previous_day(today)
        prev_captured_at: datetime | None = None
        prev_amount: float | None = None
        prev_count = 0
        if prev_day is not None:
            try:
                async with self._repo_scope() as repo:
                    local_clock = captured_at.time().replace(tzinfo=None)
                    target = combine_cn(prev_day, local_clock)
                    prev_captured_at = await repo.sector_flow_capture_at_or_before(
                        trade_date=prev_day, at_or_before=target
                    )
                    if prev_captured_at is not None:
                        prev_amount, prev_count = await repo.sector_flow_tick_turnover(
                            captured_at=prev_captured_at
                        )
                        if prev_amount is not None:
                            prev_amount = float(prev_amount)
            except Exception:
                logger.warning("market_temperature: 昨日同期成交额查询失败", exc_info=True)
        if prev_captured_at is not None:
            prev_captured_at = to_cn(prev_captured_at)
        gaps: list[str] = []
        change_ratio: float | None = None
        if prev_amount is not None and prev_amount > 0:
            change_ratio = round((amount / prev_amount) - 1.0, 4)
        else:
            gaps.append("turnover.prev_capture_unavailable")
        age_seconds = max(0.0, (moment - captured_at).total_seconds())
        stale = age_seconds > TURNOVER_STALE_AFTER_SECONDS
        if stale:
            gaps.append("turnover.stale")
        return {
            "available": True,
            "trade_date": today.isoformat(),
            "captured_at": captured_at,
            "captured_at_text": captured_at.strftime("%H:%M"),
            "age_seconds": round(age_seconds, 1),
            "stale": stale,
            "amount": round(amount, 2),
            "code_count": int(code_count),
            "prev_trade_date": prev_day.isoformat() if prev_day else None,
            "prev_captured_at": prev_captured_at,
            "prev_captured_at_text": prev_captured_at.strftime("%H:%M")
            if prev_captured_at
            else None,
            "prev_amount": round(prev_amount, 2) if prev_amount is not None else None,
            "prev_code_count": int(prev_count),
            "amount_change_ratio": change_ratio,
            "gaps": gaps,
            "note": "全市场近似成交额=该拍 sector_flow_tick 的 Σamount（个股当日累计成交额）；"
            "昨日取同一时刻或之前最近一拍",
        }


class GetStockTemperature:
    """个股盘中微观结构快照（ring 优先，本地 quote_tick/quote_book 回退）。"""

    def __init__(
        self,
        *,
        repo_scope: RepoScope,
        ring: Callable[[], QuoteStreamRing | None] | None = None,
        relative_strength: GetRelativeStrength | None = None,
        clock: Callable[[], datetime] = now_cn,
        summary_max_chars: int = STOCK_SUMMARY_MAX_CHARS,
    ) -> None:
        self._repo_scope = repo_scope
        self._ring = ring
        self._relative_strength = relative_strength
        self._clock = clock
        self._summary_max_chars = summary_max_chars

    async def execute(
        self,
        code: str,
        *,
        window_seconds: int = STOCK_WINDOW_DEFAULT_SECONDS,
        include_points: bool = True,
        include_relative_strength: bool = True,
        now: datetime | None = None,
    ) -> ToolResult:
        normalized = normalize_code(code)
        if window_seconds < STOCK_WINDOW_MIN_SECONDS or window_seconds > STOCK_WINDOW_MAX_SECONDS:
            raise InvalidArgument(
                f"window_seconds 必须在 {STOCK_WINDOW_MIN_SECONDS}–{STOCK_WINDOW_MAX_SECONDS} 之间"
            )
        moment = to_cn(now or self._clock())
        today = trade_date_of(moment)

        ring_obj = self._ring() if self._ring is not None else None
        ring_enabled = ring_obj is not None
        ticks: list[TempTick] = []
        books: list[TempBook] = []
        tick_source = "none"
        book_source = "none"
        if ring_obj is not None:
            ring_ticks, ring_books = _samples_from_ring(
                _ring_today_entries(ring_obj, normalized, moment, today), today, moment
            )
            if ring_ticks:
                ticks = ring_ticks
                tick_source = "quote_stream_ring"
            if ring_books:
                books = ring_books
                book_source = "quote_stream_ring"

        name: str | None = None
        db_ticks: list[Mapping[str, Any]] = []
        db_books: list[Mapping[str, Any]] = []
        lookback = max(window_seconds * 3, DB_FALLBACK_LOOKBACK_SECONDS)
        since = moment - timedelta(seconds=lookback)
        try:
            async with self._repo_scope() as repo:
                if not ticks:
                    db_ticks = list(
                        await repo.recent_quote_ticks(normalized, since=since, until=moment) or []
                    )
                if not books:
                    db_books = list(
                        await repo.recent_quote_books(normalized, since=since, until=moment) or []
                    )
                name = await repo.stock_name(normalized)
        except Exception:
            logger.warning(
                "market_temperature: 本地行情回退失败 code=%s", normalized, exc_info=True
            )

        if not ticks and db_ticks:
            ticks = _ticks_from_db(db_ticks)
            if ticks:
                tick_source = "quote_tick_db"
        if not books and db_books:
            books = _books_from_db(db_books)
            if books:
                book_source = "quote_book_db"

        microstructure = compute_microstructure(
            ticks=ticks,
            books=books,
            window_seconds=window_seconds,
            now=moment,
            stale_after_seconds=MICRO_STALE_AFTER_SECONDS,
            max_points=STOCK_MAX_POINTS,
        )
        if not include_points:
            microstructure["points"] = []
        micro_available = bool(microstructure.get("available"))
        status = "ok"
        if not micro_available:
            status = "not_available"
        elif microstructure.get("stale"):
            status = "stale"

        relative: dict[str, Any] | None = None
        if include_relative_strength and self._relative_strength is not None:
            try:
                rs_result = await self._relative_strength.execute(normalized)
                relative = _relative_section(rs_result)
            except Exception:
                logger.warning(
                    "market_temperature: relative_strength 查询失败 code=%s",
                    normalized,
                    exc_info=True,
                )
                relative = {"available": False, "gap": "relative_strength.error"}

        gaps = [str(gap) for gap in (microstructure.get("gaps") or [])]
        payload: dict[str, Any] = {
            "code": normalized,
            "name": name,
            "trade_date": today.isoformat(),
            "status": status,
            "rule_version": TEMPERATURE_RULE_VERSION,
            "display_only": True,
            "context": {
                "is_trading_day": is_trading_day(today),
                "is_continuous_trading": is_continuous_trading(moment),
                "now": to_beijing_iso(moment),
            },
            "microstructure": microstructure,
            "relative_strength": relative,
            "source": {
                "ticks": tick_source,
                "books": book_source,
                "ring_enabled": ring_enabled,
                "window_seconds": window_seconds,
                "db_lookback_seconds": lookback,
            },
            "gaps": gaps,
        }
        payload["summary"] = render_stock_summary(payload, max_chars=self._summary_max_chars)
        as_of = microstructure.get("last_ts") if micro_available else moment
        return ToolResult.ok_result(
            payload,
            evidence=_STOCK_EVIDENCE,
            as_of=as_of if isinstance(as_of, datetime) else moment,
            notes=[
                "量/额为当日累计值；涨跌/量比/偏离均为 ratio；points 默认最多 40 个等距点，可用 include_points=false 省略"
            ],
        )


class GetSectorTemperature:
    """板块盘中温度快照：相对强度/名次 + 成分涨停与连板龙头/跟随 + 覆盖。"""

    def __init__(
        self,
        *,
        repo_scope: RepoScope,
        emotion: GetEmotion,
        sector_board: GetSectorBoard,
        clock: Callable[[], datetime] = now_cn,
        summary_max_chars: int = SECTOR_SUMMARY_MAX_CHARS,
    ) -> None:
        self._repo_scope = repo_scope
        self._emotion = emotion
        self._sector_board = sector_board
        self._clock = clock
        self._summary_max_chars = summary_max_chars

    def _unavailable_payload(
        self,
        *,
        code: str,
        meta: Mapping[str, Any],
        kind: str,
        trade_date: str | None,
        member_count: int | None,
        gaps: list[str],
    ) -> dict[str, Any]:
        return {
            "sector_code": code,
            "sector_name": meta.get("board_name"),
            "kind": kind,
            "trade_date": trade_date,
            "status": "not_available",
            "rule_version": TEMPERATURE_RULE_VERSION,
            "display_only": True,
            "sector_temperature": {
                "available": False,
                "sector_name": meta.get("board_name"),
                "kind": kind,
                "trade_date": trade_date,
                "stale": None,
                "data_source": None,
                "captured_at": None,
                "strength": {},
                "breadth": {
                    "limit_up_count": None,
                    "member_count": member_count,
                    "zt_ratio": None,
                    "up_count": None,
                    "down_count": None,
                },
                "relative": {},
                "leader": None,
                "followers": {"count": 0, "top": []},
                "kind_board_count": None,
                "gaps": list(gaps),
            },
            "gaps": list(gaps),
            "summary": "",
        }

    async def execute(
        self,
        sector_code: str,
        *,
        kind: str | None = None,
        now: datetime | None = None,
    ) -> ToolResult:
        code = (sector_code or "").strip().upper()
        if not code:
            raise InvalidArgument("sector_code 不能为空")
        if kind is not None and kind not in SECTOR_KINDS:
            raise InvalidArgument(f"kind 必须是 {'/'.join(SECTOR_KINDS)}")
        moment = to_cn(now or self._clock())
        today = trade_date_of(moment)

        meta: Mapping[str, Any] | None = None
        member_codes: list[str] = []
        limit_counts: dict[str, int] = {}
        try:
            async with self._repo_scope() as repo:
                meta = await repo.sector_meta_row(code)
                if isinstance(meta, Mapping):
                    member_codes = list(await repo.sector_member_codes(code) or [])
                    if member_codes:
                        limit_counts = dict(await repo.sector_limit_up_counts([code], today) or {})
        except Exception:
            logger.exception("sector_temperature: 板块元数据查询失败 code=%s", code)
            meta = None
        if not isinstance(meta, Mapping):
            return ToolResult.missing(
                f"sector_temperature.unknown_sector: {code} 不在本地板块表（sector_meta）",
                evidence=_SECTOR_EVIDENCE,
                as_of=moment,
            )
        board_kind = str(meta.get("kind") or "industry")
        if kind is not None and board_kind != kind:
            raise InvalidArgument(f"sector_code {code} 属于 {board_kind}，与 kind={kind} 不一致")
        member_count = len(member_codes) if member_codes else None

        try:
            boards_result = await self._sector_board.execute(
                kind=board_kind, sort="change", now=moment
            )
        except Exception:
            logger.exception("sector_temperature: sector_board 查询失败 code=%s", code)
            gaps = ["sector_temperature.board_unavailable"]
            payload = self._unavailable_payload(
                code=code,
                meta=meta,
                kind=board_kind,
                trade_date=None,
                member_count=member_count,
                gaps=gaps,
            )
            payload["summary"] = render_sector_summary(payload, max_chars=self._summary_max_chars)
            return ToolResult.ok_result(payload, evidence=_SECTOR_EVIDENCE, as_of=moment)

        boards_fact = (
            boards_result.fact
            if boards_result.ok and isinstance(boards_result.fact, Mapping)
            else None
        )
        if boards_fact is None:
            gaps = ["sector_temperature.board_unavailable"]
            payload = self._unavailable_payload(
                code=code,
                meta=meta,
                kind=board_kind,
                trade_date=None,
                member_count=member_count,
                gaps=gaps,
            )
            payload["summary"] = render_sector_summary(payload, max_chars=self._summary_max_chars)
            return ToolResult.ok_result(payload, evidence=_SECTOR_EVIDENCE, as_of=moment)

        boards = [row for row in (boards_fact.get("boards") or []) if isinstance(row, Mapping)]
        board_day = boards_fact.get("trade_date")
        row = next((item for item in boards if item.get("board_code") == code), None)
        if row is None:
            gaps = ["sector_temperature.board_row_missing"]
            payload = self._unavailable_payload(
                code=code,
                meta=meta,
                kind=board_kind,
                trade_date=str(board_day) if board_day else None,
                member_count=member_count,
                gaps=gaps,
            )
            payload["summary"] = render_sector_summary(payload, max_chars=self._summary_max_chars)
            return ToolResult.ok_result(payload, evidence=_SECTOR_EVIDENCE, as_of=moment)

        gaps = []
        change_pct = _num(row.get("change_pct"))
        peers = [
            _num(item.get("change_pct"))
            for item in boards
            if item.get("board_code") != code and _num(item.get("change_pct")) is not None
        ]
        peer_values = [value for value in peers if value is not None]
        kind_mean = round(sum(peer_values) / len(peer_values), 6) if peer_values else None
        vs_kind_mean = (
            round(change_pct - kind_mean, 6)
            if (change_pct is not None and kind_mean is not None)
            else None
        )
        peer_ratio = (
            round(sum(1 for value in peer_values if value < change_pct) / len(peer_values), 4)
            if (change_pct is not None and peer_values)
            else None
        )

        emotion_fact: Mapping[str, Any] | None = None
        ladder_gap: str | None = None
        try:
            emotion_result = await self._emotion.execute(now=moment)
            if emotion_result.ok and isinstance(emotion_result.fact, Mapping):
                emotion_fact = emotion_result.fact
            else:
                ladder_gap = "sector_temperature.limit_up_ladder_unavailable"
        except Exception:
            logger.exception("sector_temperature: emotion 查询失败 code=%s", code)
            ladder_gap = "sector_temperature.limit_up_ladder_unavailable"
        if emotion_fact is not None and str(emotion_fact.get("trade_date")) != str(board_day):
            ladder_gap = "sector_temperature.leader_date_mismatch"
            emotion_fact = None
        if not member_codes:
            gaps.append("sector_temperature.members_unavailable")
        if ladder_gap:
            gaps.append(ladder_gap)

        member_set = set(member_codes)
        limit_up_members: list[dict[str, Any]] = []
        if emotion_fact is not None:
            for level in emotion_fact.get("ladder") or []:
                if not isinstance(level, Mapping):
                    continue
                days = int(level.get("days") or 1)
                for stock in level.get("stocks") or []:
                    if not isinstance(stock, Mapping):
                        continue
                    stock_code = str(stock.get("code") or "")
                    if stock_code not in member_set:
                        continue
                    limit_up_members.append(
                        {
                            "code": stock_code,
                            "name": stock.get("name"),
                            "board_count": days,
                            "price": _num(stock.get("price")),
                            "change_pct": _num(stock.get("change_pct")),
                            "seal_ratio": _num(stock.get("seal_ratio")),
                            "first_limit_time": stock.get("first_limit_time"),
                        }
                    )
            limit_up_members.sort(
                key=lambda item: (
                    -(item.get("board_count") or 0),
                    -(item.get("seal_ratio") or 0.0),
                    str(item.get("code") or ""),
                )
            )
        leader = limit_up_members[0] if limit_up_members else None
        followers_top = limit_up_members[1:6]

        limit_up_count: int | None
        zt_value = row.get("zt_count")
        if zt_value is not None:
            limit_up_count = int(zt_value)
        elif code in limit_counts:
            limit_up_count = int(limit_counts[code])
        elif emotion_fact is not None and member_codes:
            limit_up_count = len(limit_up_members)
        else:
            limit_up_count = None
        if limit_up_count is None:
            gaps.append("sector_temperature.limit_up_count_missing")

        up_count = row.get("up_count")
        down_count = row.get("down_count")
        up_total = int(up_count or 0)
        down_total = int(down_count or 0)
        up_ratio = round(up_total / (up_total + down_total), 4) if (up_total + down_total) else None
        zt_ratio = (
            round(limit_up_count / member_count, 4)
            if (limit_up_count is not None and member_count)
            else None
        )
        if change_pct is None:
            gaps.append("sector_temperature.change_pct_missing")
        if row.get("flow_missing"):
            gaps.append("sector_temperature.flow_missing")
        if row.get("snapshot_missing"):
            gaps.append("sector_temperature.snapshot_missing")
        board_stale = bool(boards_fact.get("stale"))
        if board_stale:
            gaps.append("sector_linkage.stale")
        gaps = _dedupe(gaps)

        strength = {
            "change_pct": change_pct,
            "share": _num(row.get("share")),
            "crowd": _num(row.get("crowd")),
            "main_net": _num(row.get("main_net")),
            "up_count": up_count,
            "down_count": down_count,
            "up_ratio": up_ratio,
            "zt_count": limit_up_count,
            "rank": row.get("rank"),
            "rank_pct": _num(row.get("rank_pct")),
        }
        breadth = {
            "limit_up_count": limit_up_count,
            "member_count": member_count,
            "zt_ratio": zt_ratio,
            "up_count": up_count,
            "down_count": down_count,
            "up_ratio": up_ratio,
        }
        relative = {
            "kind_mean_change_pct": kind_mean,
            "vs_kind_mean_change_pct": vs_kind_mean,
            "peer_count": len(peer_values),
            "peer_ratio": peer_ratio,
        }
        status = "stale" if board_stale else ("ok" if change_pct is not None else "partial")
        sector_temperature: dict[str, Any] = {
            "available": True,
            "sector_name": meta.get("board_name") or row.get("board_name"),
            "kind": board_kind,
            "trade_date": str(board_day) if board_day else None,
            "stale": board_stale,
            "data_source": boards_fact.get("data_source"),
            "captured_at": boards_fact.get("captured_at"),
            "strength": strength,
            "breadth": breadth,
            "relative": relative,
            "leader": leader,
            "followers": {"count": len(followers_top), "top": followers_top},
            "kind_board_count": len(boards),
            "gaps": gaps,
        }
        payload = {
            "sector_code": code,
            "sector_name": meta.get("board_name") or row.get("board_name"),
            "kind": board_kind,
            "trade_date": str(board_day) if board_day else None,
            "status": status,
            "rule_version": TEMPERATURE_RULE_VERSION,
            "display_only": True,
            "sector_temperature": sector_temperature,
            "gaps": list(gaps),
        }
        payload["summary"] = render_sector_summary(payload, max_chars=self._summary_max_chars)
        return ToolResult.ok_result(
            payload,
            evidence=_SECTOR_EVIDENCE,
            as_of=boards_result.as_of or moment,
            notes=[
                "板块 相对/名次按同 kind 板块对比；涨停/连板龙头来自当日情绪梯队，仅匹配本地成分股"
            ],
        )
