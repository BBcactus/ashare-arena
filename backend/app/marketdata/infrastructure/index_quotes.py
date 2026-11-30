"""指数实时报价的进程级缓存：一次 `ulist` 取一批，跨端点 / 跨请求共享。

为什么单独一层（2026-11-30 东财封禁事故的整改项）：
- 顶栏 `/market/index-snapshot` 要 6 个国内指数、行情页 `/market/indexes` 要 14 个
  国内 + 一堆国外盘，两条链路各自 10s 轮询。若各自调适配器，缓存键（secids 集合）
  不同 → 10 秒内打两次 `ulist`；浏览器开多标签就再翻倍。
- 所以缓存粒度拆到**单个 secid**，并且一次刷新按「整张指数目录」补齐：`ulist` 一次
  能带几十个 secid，代价和带 6 个几乎一样，换来的是两条链路、多个标签页看到同一份
  10 秒快照——**上游次数只跟时间有关，跟调用方数量无关**。
- 刷新失败不缓存成功值，但会返回 `grace_seconds` 内的旧报价：封禁/熔断期间顶栏还能
  显示几十秒前的点位，比退回上一交易日收盘更接近事实（`as_of` 会如实带出来）。

熔断与限流不在这里做——那是传输层（`infrastructure/circuit.py`）的职责，本层只负责
「别打多余的上游」。缓存是进程内的（单进程部署够用），多进程部署前要换 Redis。
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable

from app.marketdata.domain.models import IndexQuote

logger = logging.getLogger(__name__)

#: 与 `EastmoneyAdapter.INDEX_QUOTE_TTL` 同口径：10 秒一拍，正好对齐前端轮询。
DEFAULT_QUOTE_TTL = 10.0
#: 上游刷新失败时，旧报价还能顶多久（超过就退回日线，绝不无限期冒充实时）。
DEFAULT_GRACE_SECONDS = 120.0

QuoteFetcher = Callable[[list[str]], Awaitable[dict[str, IndexQuote]]]


class IndexQuoteCache:
    """`secids -> IndexQuote` 的进程级 TTL 缓存（默认 10s，带 single-flight）。

    - `prefetch`：任何一次刷新都顺带取回的 secid 集合（容器传整个指数目录）。
      这样「6 个」和「14 个」两种请求共享同一份结果，不会各打一次上游。
    - 缓存键是单个 secid，所以调用方要什么子集都给得出来，不受第一次请求的集合约束。
    """

    def __init__(
        self,
        fetch: QuoteFetcher,
        *,
        prefetch: Iterable[str] = (),
        ttl: float = DEFAULT_QUOTE_TTL,
        grace_seconds: float = DEFAULT_GRACE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetch = fetch
        self._prefetch = tuple(dict.fromkeys(prefetch))
        self._ttl = ttl
        self._grace = grace_seconds
        self._clock = clock
        self._entries: dict[str, tuple[float, IndexQuote]] = {}
        self._lock = asyncio.Lock()
        self.fetches = 0  # 观测用：真正打到上游的次数（测试与排障都看它）

    async def get(self, secids: Iterable[str]) -> dict[str, IndexQuote]:
        wanted = list(dict.fromkeys(s for s in secids if s))
        if not wanted:
            return {}
        failed = False
        if any(not self._fresh(secid) for secid in wanted):
            async with self._lock:
                # 双检：等锁期间别人可能已经刷过一轮了
                missing = [secid for secid in wanted if not self._fresh(secid)]
                if missing:
                    failed = not await self._refresh(missing)
        return {
            secid: quote
            for secid in wanted
            if (quote := self._pick(secid, failed)) is not None
        }

    # ---------------------------------------------------------------- 内部
    def _fresh(self, secid: str) -> bool:
        entry = self._entries.get(secid)
        return entry is not None and entry[0] > self._clock()

    def _pick(self, secid: str, failed: bool) -> IndexQuote | None:
        entry = self._entries.get(secid)
        if entry is None:
            return None
        expires_at, quote = entry
        now = self._clock()
        if expires_at > now:
            return quote
        # 刷新失败（上游不可用/熔断）时允许用宽限期内的旧值；过期太久的宁可没有。
        if failed and now - expires_at < self._grace:
            return quote
        return None

    async def _refresh(self, missing: list[str]) -> bool:
        """按「缺失 secid ∪ prefetch」拉一次；返回是否成功（决定旧值能不能顶）。"""
        batch = list(dict.fromkeys([*missing, *self._prefetch]))
        self.fetches += 1
        try:
            quotes = await self._fetch(batch)
        except Exception as exc:  # noqa: BLE001 - 上游任何失败都不该让接口 500
            logger.warning(
                "指数实时报价刷新失败（secids=%d），回落日线/旧值：%s", len(batch), exc
            )
            return False
        expires_at = self._clock() + self._ttl
        for secid, quote in quotes.items():
            self._entries[secid] = (expires_at, quote)
        return True
