"""进程内 TTL 缓存：数据源软限流（个股 20s / 板块 60s，见 docs/data-source-inventory.md §5）。

单进程内有效；多进程部署时需换 Redis 版本（后续在 shared/infra 补）。
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any


class TTLCache:
    """极简异步 TTL 缓存：`get_or_set(key, ttl, factory)`。"""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._data: dict[str, tuple[float, Any]] = {}
        self._lock = asyncio.Lock()

    async def get(self, key: str) -> Any | None:
        async with self._lock:
            item = self._data.get(key)
            if item is None:
                return None
            expires_at, value = item
            if expires_at <= self._clock():
                self._data.pop(key, None)
                return None
            return value

    async def set(self, key: str, value: Any, ttl_seconds: float) -> None:
        async with self._lock:
            self._data[key] = (self._clock() + ttl_seconds, value)

    async def get_or_set(
        self,
        key: str,
        ttl_seconds: float,
        factory: Callable[[], Awaitable[Any]],
    ) -> Any:
        """命中直接返回；未命中时**在锁内**调用 factory，避免缓存击穿并发打满数据源。"""
        async with self._lock:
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
