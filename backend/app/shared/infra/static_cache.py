"""进程内静态构建缓存：公开分发物按 key 复用一次构建结果。

为什么需要：`/api/v1/listener/package` 与 `/api/v1/skill.zip` 都是匿名端点，每次请求都
重新收集源码 / 切文档 / 压缩 zip（实测数百毫秒）。这些包的内容在进程生命周期内不变
（改代码要重启才生效），所以按 base_url 缓存一次构建结果即可；否则匿名请求就是免费的
CPU 放大器，还能把事件循环上的撮合与调度一起拖慢。

与 `shared/infra/cache.py` 的 `TTLCache` 不同：
- 条目**不过期**（包内容静态，重启进程才刷新）；
- 但缓存**必须有界**：键来自 `PUBLIC_BASE_URL` / Host 白名单，归一后变体有限，
  maxsize 仍兜住「以后有人拿未归一化的 Host 当键」这种退化，避免无界增长。

并发语义：
- 命中路径只拿一把短期 `state` 锁（读字典 + move_to_end），**绝不等正在跑的构建**；
- 未命中走 `build` 锁，同 key 并发只触发一次构建，其余请求等结果；
- 构建抛异常不写缓存、锁自动释放，下一次请求可重试。

进程内有效；多 worker 部署时每个 worker 各自构建一次（每个进程一份同样内容，可接受）。
"""
from __future__ import annotations

import asyncio
import logging
import threading
from collections import OrderedDict
from collections.abc import Callable

logger = logging.getLogger(__name__)

__all__ = ["StaticBuildCache"]


class StaticBuildCache[V]:
    """有界 LRU + single-flight 的静态构建缓存。

    `normalize` 把调用方 key 归一到缓存 key（例如 base_url 的大小写 / 默认端口 /
    尾斜杠）。缓存只认归一后的 key，所以调用方传 `HTTP://Host:80/` 与
    `http://host` 会落到同一条目。
    """

    def __init__(
        self,
        *,
        name: str,
        maxsize: int = 8,
        normalize: Callable[[str], str] | None = None,
    ) -> None:
        if maxsize < 1:
            raise ValueError("maxsize 必须 >= 1")
        self._name = name
        self._maxsize = maxsize
        self._normalize = normalize or (lambda key: key)
        self._entries: OrderedDict[str, V] = OrderedDict()
        # `state` 只保护字典（微秒级）；`build` 在构建期间持有，避免同 key 击穿。
        # 两把锁分开：命中请求不会被慢构建挡住（命中路径不碰 build 锁）。
        self._state = threading.Lock()
        self._build = threading.Lock()
        self._hits = 0
        self._builds = 0

    def _lookup(self, key: str) -> V | None:
        with self._state:
            value = self._entries.get(key)
            if value is not None:
                self._entries.move_to_end(key)
                self._hits += 1
            return value

    def _get_or_build(self, key: str, build: Callable[[str], V]) -> V:
        # 在 worker 线程里执行（见 `get`），构建期间不占事件循环。
        with self._build:
            hit = self._lookup(key)
            if hit is not None:
                return hit
            value = build(key)
            with self._state:
                self._entries[key] = value
                self._builds += 1
                while len(self._entries) > self._maxsize:
                    self._entries.popitem(last=False)
            logger.info("static cache %s: built key=%s", self._name, key)
            return value

    async def get(self, key: str, build: Callable[[str], V]) -> V:
        """命中直接返回；未命中把构建丢到线程池，避免阻塞事件循环。"""
        normalized = self._normalize(key)
        hit = self._lookup(normalized)
        if hit is not None:
            return hit
        return await asyncio.to_thread(self._get_or_build, normalized, build)

    def clear(self) -> None:
        """清空条目与统计（测试用；运行期靠重启进程刷新，不主动失效）。"""
        with self._state:
            self._entries.clear()
            self._hits = 0
            self._builds = 0

    def stats(self) -> dict[str, int]:
        with self._state:
            return {
                "hits": self._hits,
                "builds": self._builds,
                "entries": len(self._entries),
                "maxsize": self._maxsize,
            }