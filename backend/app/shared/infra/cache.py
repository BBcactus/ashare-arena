"""进程内 TTL 缓存：数据源软限流（个股 20s / 板块 60s，见 docs/data-source-inventory.md §5）。

单进程内有效；多进程部署时需换 Redis 版本（后续在 shared/infra 补）。
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any


class TTLCache:
    """极简异步 TTL 缓存：`get_or_set(key, ttl, factory)`。

    并发语义（singleflight）：
    - 命中缓存的请求走**无锁快读**，不被任何慢请求阻塞；
    - 未命中时按 key 各持一把锁，**同 key 并发只触发一次 factory**，不同 key 互不阻塞；
    - factory 抛异常时不缓存、锁正常释放，后续请求可重试。
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._data: dict[str, tuple[float, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()

    async def get(self, key: str) -> Any | None:
        item = self._data.get(key)
        if item is None:
            return None
        expires_at, value = item
        if expires_at <= self._clock():
            self._data.pop(key, None)
            return None
        return value

    async def set(self, key: str, value: Any, ttl_seconds: float) -> None:
        self._data[key] = (self._clock() + ttl_seconds, value)

    async def _lock_for(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is not None:
            return lock
        async with self._locks_guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[key] = lock
            return lock

    async def get_or_set(
        self,
        key: str,
        ttl_seconds: float,
        factory: Callable[[], Awaitable[Any]],
    ) -> Any:
        """命中直接返回；未命中按 key 串行调用 factory，避免同 key 缓存击穿。"""
        item = self._data.get(key)
        if item is not None and item[0] > self._clock():
            return item[1]
        lock = await self._lock_for(key)
        async with lock:
            item = self._data.get(key)
            if item is not None and item[0] > self._clock():
                return item[1]
            value = await factory()
            self._data[key] = (self._clock() + ttl_seconds, value)
            return value

    def invalidate(self, key: str | None = None) -> None:
        if key is None:
            self._data.clear()
        else:
            self._data.pop(key, None)

    def __len__(self) -> int:
        return len(self._data)
