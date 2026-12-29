"""盘中全市场选股扫描的批量快照用例（S1）。

内部用例，**不是 MCP 工具**：返回 `LiveScreenQuoteBatch` 原样，由 analysis 的
`ScanLiveScreen`（S2）与 `ScreenQuery(live=true)` 消费。这里做短 TTL 进程内
缓存 + single-flight：分析端与选股查询复用同一份全市场快照，避免每个请求
都去打东财全市场分页（limitation / 限流）。缓存 key 是请求代码集合（排序去重），
不同代码集合不会串数据；失败不缓存。
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence

from app.marketdata.domain.models import LiveScreenQuoteBatch
from app.marketdata.domain.ports import LiveScreenQuotePort

#: 与 `DbRelativeStrengthAdapter.REALTIME_QUOTE_TTL` 同频：扫描/选股同拍。
LIVE_SCREEN_QUOTE_CACHE_TTL = 10.0


class GetLiveScreenQuotes:
    """一次全市场快照：≈56 批 × 100 只，失败批次由调用方记 gap。"""

    def __init__(
        self,
        port: LiveScreenQuotePort,
        *,
        cache_ttl: float = LIVE_SCREEN_QUOTE_CACHE_TTL,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self._port = port
        self._cache_ttl = max(0.0, float(cache_ttl))
        self._monotonic = monotonic or time.monotonic
        self._cache: tuple[float, tuple[str, ...], LiveScreenQuoteBatch] | None = None
        self._lock = asyncio.Lock()

    async def execute(self, codes: Sequence[str]) -> LiveScreenQuoteBatch:
        key = tuple(sorted({str(code) for code in codes if str(code)}))
        if not key or self._cache_ttl <= 0:
            return await self._port.get_live_screen_quotes(codes)
        cached = self._fresh(key)
        if cached is not None:
            return cached
        async with self._lock:
            cached = self._fresh(key)
            if cached is not None:
                return cached
            batch = await self._port.get_live_screen_quotes(codes)
            self._cache = (self._monotonic() + self._cache_ttl, key, batch)
            return batch

    def _fresh(self, key: tuple[str, ...]) -> LiveScreenQuoteBatch | None:
        cache = self._cache
        if cache is None:
            return None
        expires_at, cached_key, batch = cache
        if cached_key != key or self._monotonic() >= expires_at:
            return None
        return batch


__all__ = ["LIVE_SCREEN_QUOTE_CACHE_TTL", "GetLiveScreenQuotes"]
