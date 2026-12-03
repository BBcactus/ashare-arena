"""读行情用例：行情 / 盘口 / K 线。数字归工具，判断归 agent。"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime

from app.marketdata.domain import index_catalog
from app.marketdata.domain.ports import DepthPort, KlineHistoryPort, KlinePort, QuotePort
from app.marketdata.domain.source_health import current_source
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import (
    CONTINUOUS_AM_START,
    KLINE_READY,
    MARKET_CLOSE,
    now_cn,
    to_beijing_iso,
    to_cn,
)
from app.shared.kernel.trading_rules import normalize_code

logger = logging.getLogger(__name__)

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

_PERIODS = {"1d", "1w", "1m"}
_ADJUSTS = {"qfq", "hfq", "none"}
# 批量行情上限：自选/持仓一次最多补 50 只，防一次请求打爆上游
MAX_BATCH_QUOTES = 50


class GetQuote:
    def __init__(self, port: QuotePort) -> None:
        self._port = port

    async def execute(self, code: str) -> ToolResult:
        c = normalize_code(code)
        try:
            quote = await self._port.get_quote(c)
        except DataUnavailable as exc:
            return missing(
                str(exc), evidence=f"实时行情；source={current_source() or 'unknown'}"
            )
        if quote.price <= 0:
            return missing(
                f"{c} 最新价为 0（停牌 / 未开盘 / 数据源异常）",
                evidence=f"实时行情；source={quote.source}",
                as_of=quote.as_of,
            )
        return ok(
            quote.to_payload(),
            evidence=(
                f"实时行情 stock/get；source={quote.source}；"
                f"涨跌停按 {c} 所属板块规则计算"
            ),
            as_of=quote.as_of,
        )


class GetQuotes:
    """批量行情：自选 / 持仓一次补价（并发拉、缺的不填 0，进 gap）。"""

    def __init__(self, port: QuotePort) -> None:
        self._port = port

    async def execute(self, codes: list[str]) -> ToolResult:
        cleaned: list[str] = []
        for raw in codes:
            code = normalize_code(raw)
            if code and code not in cleaned:
                cleaned.append(code)
        if not cleaned:
            raise InvalidArgument("codes 不能为空")
        if len(cleaned) > MAX_BATCH_QUOTES:
            raise InvalidArgument(f"一次最多补 {MAX_BATCH_QUOTES} 只")

        quotes = await asyncio.gather(
            *(self._port.get_quote(code) for code in cleaned), return_exceptions=True
        )
        items: list[dict] = []
        missing_codes: list[str] = []
        as_of = None
        for code, result in zip(cleaned, quotes, strict=True):
            if isinstance(result, BaseException):
                missing_codes.append(code)
                continue
            if result.price <= 0:
                missing_codes.append(code)
                continue
            payload = result.to_payload()
            payload.pop("ingested_at", None)
            items.append(payload)
            as_of = max(as_of, result.as_of) if as_of else result.as_of

        gap = None
        if missing_codes:
            gap = f"{len(missing_codes)} 只没有实时价（停牌/未开盘/数据源异常）：{','.join(missing_codes)}"
        sources = sorted({str(item.get("source") or "") for item in items})
        source_text = ",".join(sources) if len(sources) > 1 else (sources[0] if sources else "unknown")
        return ToolResult(
            fact={"items": items, "count": len(items), "missing": missing_codes},
            gap=gap,
            evidence=f"实时行情 stock/get（批量并发）；source={source_text}",
            as_of=as_of,
        )


class GetDepth:
    def __init__(self, port: DepthPort) -> None:
        self._port = port

    async def execute(self, code: str) -> ToolResult:
        c = normalize_code(code)
        try:
            depth = await self._port.get_depth(c)
        except DataUnavailable as exc:
            return missing(
                str(exc), evidence=f"五档盘口；source={current_source() or 'unknown'}"
            )
        if not depth.bids and not depth.asks:
            return missing(f"{c} 五档为空（停牌 / 集合竞价前）", as_of=depth.ts)
        return ok(
            depth.to_payload(),
            evidence=f"五档盘口（手×100 转股）；source={depth.source}",
            as_of=depth.ts,
        )


class GetKline:
    def __init__(self, port: KlinePort, *, history_port: KlineHistoryPort | None = None) -> None:
        self._port = port
        self._history_port = history_port

    async def execute(
        self, code: str, *, period: str = "1d", count: int = 100, adjust: str = "qfq",
        full_history: bool = False,
    ) -> ToolResult:
        c = normalize_code(code)
        _validate(period, count, adjust)
        try:
            if full_history:
                if period != "1d":
                    raise InvalidArgument("全历史读取仅支持日线")
                if self._history_port is None:
                    raise DataUnavailable("本地历史日线未接线")
                bars = await self._history_port.get_kline_daily_all(c, adjust=adjust)
            else:
                bars = await self._port.get_kline_daily(c, count=count, adjust=adjust, period=period)
        except DataUnavailable as exc:
            return missing(
                str(exc), evidence=f"日线；source={current_source() or 'unknown'}"
            )
        if not bars:
            return missing(f"{c} 无 {period} K 线数据（停牌 / 代码错误）")
        return ok(
            {
                "code": c,
                "period": period,
                "adjust": adjust,
                "count": len(bars),
                "bars": [bar.to_payload() for bar in bars],
            },
            evidence=(
                f"日线 klt={period} fqt={adjust}；source={bars[-1].source}"
                + ("；不复权原价" if adjust == "none" else "；价格已复权")
            ),
            as_of=bars[-1].as_of,
        )


class GetIndexKline:
    """指数日线：国内走 `index_kline`，外盘/港股/期货走 `overseas_kline`。

    两条数据链路按 `index_catalog.IndexDef.series` 分派，调用方只需要一个 key
    （`sh` / `sh50` / `100.HSI` / `104.CN00Y`）。外盘只有日线：`period != 1d` 返回
    200 + gap，而不是假装能聚合出周线。
    """

    def __init__(self, port: KlinePort, repo_scope: RepoScope | None = None, *, history_port: KlineHistoryPort | None = None) -> None:
        self._port = port
        self._repo_scope = repo_scope
        self._history_port = history_port

    async def execute(
        self, index: str, *, period: str = "1d", count: int = 100, adjust: str = "none",
        full_history: bool = False, now: datetime | None = None,
    ) -> ToolResult:
        defn = index_catalog.get_index(index)
        if defn.series == "overseas_kline":
            return await self._overseas(defn, period=period, count=None if full_history else count)
        key = defn.key
        _validate(period, count, adjust)
        try:
            if full_history:
                if period != "1d":
                    raise InvalidArgument("全历史读取仅支持日线")
                if self._history_port is None:
                    raise DataUnavailable("本地历史日线未接线")
                bars = await self._history_port.get_index_kline_all(key, adjust=adjust)
            else:
                bars = await self._port.get_index_kline(key, count=count, adjust=adjust, period=period)
        except DataUnavailable as exc:
            return missing(
                str(exc), evidence=f"指数日线；source={current_source() or 'unknown'}"
            )
        if not bars:
            return missing(f"{key} 无 {period} K 线数据")
        moment = to_cn(now or now_cn())
        live_gap = None
        # 全历史只从本地读取；盘中仅补当天一根，不重新回源拉历史、不写日终表。
        if full_history and is_trading_day(moment.date()) and CONTINUOUS_AM_START <= moment.time() < KLINE_READY:
            try:
                recent = await self._port.get_index_kline(key, count=2, adjust=adjust, period="1d")
                current = next((bar for bar in reversed(recent) if bar.trade_date == moment.date()), None)
                if current is None:
                    raise DataUnavailable("上游尚未返回当天日线")
                if not (0 < current.low <= min(current.open, current.close) <= max(current.open, current.close) <= current.high):
                    raise DataUnavailable("当天日线价格范围无效")
                by_day = {bar.trade_date: bar for bar in bars}
                by_day[current.trade_date] = current
                bars = [by_day[day] for day in sorted(by_day)]
            except DataUnavailable as exc:
                logger.warning("指数全历史叠加当日线失败 key=%s: %s", key, exc)
                live_gap = f"当天日线暂不可用：{exc}"
        payloads = [bar.to_payload() for bar in bars]
        for bar, payload in zip(bars, payloads, strict=True):
            payload["is_final"] = bar.trade_date < moment.date() or (bar.trade_date == moment.date() and moment.time() >= MARKET_CLOSE)
            # 部分备用源把盘中线的 as_of 固定为 15:00，用采集时点限定，避免未来时间。
            if not payload["is_final"] and bar.as_of > moment:
                payload["as_of"] = to_beijing_iso(min(moment, bar.ingested_at))
        return ToolResult(
            fact={
                "index": key,
                "name": defn.name,
                "series": defn.series,
                "period": period,
                "count": len(bars),
                "bars": payloads,
            },
            evidence=f"指数日线（{key}）；source={bars[-1].source}",
            as_of=datetime.fromisoformat(payloads[-1]["as_of"]),
            gap=live_gap,
        )

    async def _overseas(
        self, defn: index_catalog.IndexDef, *, period: str, count: int | None
    ) -> ToolResult:
        if period != "1d":
            return missing(
                f"{defn.name} 只有日线，不支持 {period}",
                evidence="overseas_kline（每日 06:00 后增量采集）",
            )
        if count is not None and not 1 <= count <= 20000:
            raise InvalidArgument("外盘 count 必须在 1..20000")
        if self._repo_scope is None:
            return missing(
                f"外盘仓库未接线，读不到 {defn.name} 日线",
                evidence="overseas_kline",
            )
        try:
            async with self._repo_scope() as repo:
                grouped = await repo.overseas_bars([defn.secid], count=None if count is None else count + 1)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - 缺库/缺表都要转 gap，不能 500
            logger.warning("读取外盘日线失败 secid=%s: %s", defn.secid, exc)
            return missing(
                f"本地库读取 {defn.name} 日线失败：{exc}",
                evidence="overseas_kline",
            )
        rows = grouped.get(defn.secid) or []
        if not rows:
            return missing(
                f"本地库没有 {defn.name}（{defn.secid}）的日线，需要先跑外盘采集",
                evidence="overseas_kline",
            )
        # 第一根多取的只用于算涨幅，不对外返回；最多返回 count 根。
        start = 0 if count is None else max(1, len(rows) - count)
        bars = [self._overseas_bar(defn, rows[i], rows[i - 1] if i else {}) for i in range(start, len(rows))]
        last_moment = index_catalog.close_moment(defn, rows[-1]["us_date"])
        return ok(
            {
                "index": defn.key,
                "name": defn.name,
                "series": defn.series,
                "market": defn.market,
                "currency": defn.currency,
                "continuous": defn.continuous,
                "period": "1d",
                "count": len(bars),
                "bars": bars,
            },
            evidence=f"本地库 overseas_kline（{defn.secid}，每日增量采集）",
            as_of=last_moment,
        )

    @staticmethod
    def _overseas_bar(defn: index_catalog.IndexDef, row: dict, prev: dict) -> dict:
        close = _float_or_none(row.get("close"))
        prev_close = _float_or_none(prev.get("close"))
        change_pct = (
            close / prev_close - 1
            if close is not None and prev_close not in (None, 0)
            else None
        )
        trade_date = row.get("us_date")
        moment = (
            index_catalog.close_moment(defn, trade_date)
            if trade_date is not None
            else None
        )
        return {
            "trade_date": trade_date.isoformat() if trade_date else None,
            "open": _str_or_none(row.get("open")),
            "high": _str_or_none(row.get("high")),
            "low": _str_or_none(row.get("low")),
            "close": _str_or_none(row.get("close")),
            "volume": row.get("volume"),
            "amount": _str_or_none(row.get("amount")),
            "change_pct": change_pct,
            "as_of": to_beijing_iso(moment),
            "ingested_at": to_beijing_iso(row.get("ingested_at")),
            "source": "db",
        }


def _validate(period: str, count: int, adjust: str) -> None:
    if period not in _PERIODS:
        raise InvalidArgument(f"period 仅支持 {sorted(_PERIODS)}")
    if adjust not in _ADJUSTS:
        raise InvalidArgument(f"adjust 仅支持 {sorted(_ADJUSTS)}")
    if not 1 <= count <= 20000:
        raise InvalidArgument("count 必须在 1..20000")


def _float_or_none(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _str_or_none(value: object) -> str | None:
    return None if value is None else str(value)
