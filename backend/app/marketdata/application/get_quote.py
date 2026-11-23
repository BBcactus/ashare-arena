"""读行情用例：行情 / 盘口 / K 线。数字归工具，判断归 agent。"""
from __future__ import annotations

import asyncio

from app.marketdata.domain.ports import DepthPort, KlinePort, QuotePort
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.trading_rules import normalize_code

_PERIODS = {"1d", "1w", "1m"}
_ADJUSTS = {"qfq", "hfq", "none"}
_INDEX_ALIASES = {"sh", "sz", "cyb", "kc50", "bj50", "hs300"}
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
            return missing(str(exc), evidence="东财 push2 实时行情")
        if quote.price <= 0:
            return missing(
                f"{c} 最新价为 0（停牌 / 未开盘 / 数据源异常）",
                evidence="东财 push2 实时行情",
                as_of=quote.as_of,
            )
        return ok(
            quote.to_payload(),
            evidence=f"东财 push2 stock/get；涨跌停按 {c} 所属板块规则计算",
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
        return ToolResult(
            fact={"items": items, "count": len(items), "missing": missing_codes},
            gap=gap,
            evidence="东财 push2 stock/get（批量并发）",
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
            return missing(str(exc), evidence="腾讯 qt.gtimg.cn 五档")
        if not depth.bids and not depth.asks:
            return missing(f"{c} 五档为空（停牌 / 集合竞价前）", as_of=depth.ts)
        return ok(
            depth.to_payload(),
            evidence="腾讯 qt.gtimg.cn 五档（手×100 转股）",
            as_of=depth.ts,
        )


class GetKline:
    def __init__(self, port: KlinePort) -> None:
        self._port = port

    async def execute(
        self, code: str, *, period: str = "1d", count: int = 100, adjust: str = "qfq"
    ) -> ToolResult:
        c = normalize_code(code)
        _validate(period, count, adjust)
        try:
            bars = await self._port.get_kline_daily(
                c, count=count, adjust=adjust, period=period
            )
        except DataUnavailable as exc:
            return missing(str(exc), evidence="东财 push2his kline/get")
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
                f"东财 push2his kline/get klt={period} fqt={adjust}"
                + ("（不复权原价）" if adjust == "none" else "（价格已复权）")
            ),
            as_of=bars[-1].as_of,
        )


class GetIndexKline:
    def __init__(self, port: KlinePort) -> None:
        self._port = port

    async def execute(
        self, index: str, *, period: str = "1d", count: int = 100, adjust: str = "none"
    ) -> ToolResult:
        key = index.strip().lower()
        if key not in _INDEX_ALIASES:
            raise InvalidArgument(f"指数仅支持 {sorted(_INDEX_ALIASES)}")
        _validate(period, count, adjust)
        try:
            bars = await self._port.get_index_kline(
                key, count=count, adjust=adjust, period=period
            )
        except DataUnavailable as exc:
            return missing(str(exc), evidence="东财 push2his kline/get（指数）")
        if not bars:
            return missing(f"{key} 无 {period} K 线数据")
        return ok(
            {
                "index": key,
                "period": period,
                "count": len(bars),
                "bars": [bar.to_payload() for bar in bars],
            },
            evidence=f"东财 push2his kline/get（指数 {key}）",
            as_of=bars[-1].as_of,
        )


def _validate(period: str, count: int, adjust: str) -> None:
    if period not in _PERIODS:
        raise InvalidArgument(f"period 仅支持 {sorted(_PERIODS)}")
    if adjust not in _ADJUSTS:
        raise InvalidArgument(f"adjust 仅支持 {sorted(_ADJUSTS)}")
    if not 1 <= count <= 2000:
        raise InvalidArgument("count 必须在 1..2000")
