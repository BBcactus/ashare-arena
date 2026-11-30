"""上游按 host 令牌桶限速：所有调用方共享一份配额，事前掐住扇出。

为什么放在传输层（item 327，2026-11-30 东财封禁事故的第二道整改）：
- 熔断（`circuit.py`）是**事后**止损——要等同一 host 连续失败 N 次才冷却；
  但封禁之前的那一轮扇出本身就已经在「越试越像攻击」了。事前限速补的是这一段：
  任何调用方（REST 轮询 / 定时采集 / agent 工具）共用同一个 client，也就共用同一份
  「这个 host 每秒最多发几个请求」的配额，不存在绕过限速的调用路径。
- 限速按 **host** 分桶，不是全局串行：东财的桶满了只拖慢东财，腾讯/新浪/同花顺各自
  一个桶、互不连坐（与熔断的 host 口径一致）。
- 令牌桶而不是固定窗口：桶里始终能一次性放 `burst` 个请求（冷启动的并发批次不用
  一个个等），之后按 `rate` 匀速补充，平均速率稳定在上限附近。

**预留式排队（不是「取不到就睡一会再试」）**：`TokenBucket.reserve()` 预支一个令牌、
返回「你还需要等多久」，每个调用方拿到的是**互不相同**的未来时点
（now, now+1/rate, now+2/rate…），睡自己那一段就够，醒来不再重试。这一点是刻意的：
重试式写法在并发下会惊群——50 个等待方同时醒来只有一个拿到令牌，其余重算出更小的
等待，而 `monotonic + 1e-10` 在浮点精度下根本不前进，于是空转几百万次（活锁）。
预留式还顺带让 `reserve()` 变成纯同步调用，单线程 asyncio 下天然原子，不需要锁。

与熔断的协同（组合顺序见 `transport.build_client`）：
- 熔断在**外层**：冷却期内 `before_call` 直接抛 `SourceCoolingDown`，根本不进入
  限速器，也就**不消耗令牌**——冷却期不占配额，恢复后的第一拍不会被排队拖慢。
- 限速超时抛 `UpstreamRateLimited`（`UpstreamBlocked` 子类，等价于
  `httpx.ConnectError`），适配器现有的 `except httpx.HTTPError` 降级路径照常生效；
  熔断器**不记账**（我们主动没发请求，不是上游故障），否则高负载会自己把自己熔断。

语义：
- 排队等待超过上限（`max_wait` 秒）→ 抛 `UpstreamRateLimited`，按「上游暂不可用」
  走既有回落/降级，**不无限阻塞**；
- 日志 `event=upstream.rate_limited source=… host=… waited=…s queue=…`（被延后但最终
  发出记 debug，排队超上限记 warning），字段风格与 `upstream.cooling_down` 一致；
- `rate <= 0` 关闭限速（本地调试/压测用），一次也不等。
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

import httpx

from app.marketdata.infrastructure.circuit import UpstreamBlocked, source_label

logger = logging.getLogger(__name__)

#: 单进程单 host 的默认速率。事故现场实测 162 次/60 秒 ≈ 2.7 req/s 就已经被反爬，
#: 8 req/s 给正常合批留约 3 倍余量，同时把「逐只扇出」这类写法压回个位数。
DEFAULT_RATE_LIMIT = 8.0
#: 冷启动/并发批次一次最多放多少个，之后按 rate 匀速补。
DEFAULT_RATE_BURST = 16
#: 等令牌的上限（秒）。远小于 `http_timeout=10`，拿不到就尽快降级，别把请求叠起来。
DEFAULT_MAX_WAIT = 2.0


class UpstreamRateLimited(UpstreamBlocked):
    """等令牌超时：上游暂不可用，本次请求一个字节都没发。

    与 `SourceCoolingDown` 同宗（`UpstreamBlocked` → `httpx.ConnectError`），
    适配器与 fallback 链的 `except httpx.HTTPError` 会照旧把它降级成
    `DataUnavailable`；带重试的适配器识别后应停止重试（排队已经超上限，再等一轮
    只会把调用方阻塞得更久）。
    """


class TokenBucket:
    """固定容量令牌桶：容量 = burst，按 rate 个/秒补充。时钟可注入，便于测试。"""

    def __init__(
        self,
        *,
        rate: float,
        burst: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._rate = rate
        self._capacity = float(max(1, burst))
        self._clock = clock
        # 冷启动满桶：并发批次第一拍直接放行 burst 个
        self._tokens = self._capacity
        self._updated_at = clock()

    def reserve(self) -> float:
        """预留一个令牌，返回**还需要等待的秒数**（0 表示立刻可发）。

        没令牌时令牌数走负（预支），所以并发 N 个请求会拿到 now、now+1/rate、
        now+2/rate… 互不相同的时点，各自睡自己的那一段即可，不需要醒来重试。
        """
        now = self._clock()
        elapsed = max(0.0, now - self._updated_at)
        self._updated_at = now
        self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
        self._tokens -= 1.0
        if self._tokens >= 0.0:
            return 0.0
        return -self._tokens / self._rate


class HostRateLimiter:
    """按 host 维护令牌桶的限速器；`acquire(host)` 排队到自己那一拍或超上限放弃。"""

    def __init__(
        self,
        *,
        rate: float = DEFAULT_RATE_LIMIT,
        burst: int = DEFAULT_RATE_BURST,
        max_wait: float = DEFAULT_MAX_WAIT,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._rate = rate
        self._burst = burst
        self._max_wait = max(0.0, max_wait)
        self._clock = clock
        self._sleep = sleep
        self._buckets: dict[str, TokenBucket] = {}

    @property
    def enabled(self) -> bool:
        return self._rate > 0

    def _bucket(self, host: str) -> TokenBucket:
        bucket = self._buckets.get(host)
        if bucket is None:
            bucket = TokenBucket(rate=self._rate, burst=self._burst, clock=self._clock)
            self._buckets[host] = bucket
        return bucket

    async def acquire(self, host: str) -> None:
        """排到本 host 的下一拍；排队超过 `max_wait` 就抛 `UpstreamRateLimited`。"""
        if not self.enabled:
            return
        delay = self._bucket(host).reserve()
        if delay <= 0.0:
            return
        # 抬头还有几个请求在排队：delay×rate 就是队列长度，比「重试轮次」更能定位扇出
        queue = round(delay * self._rate)
        if delay > self._max_wait:
            logger.warning(
                "event=upstream.rate_limited source=%s host=%s waited=%.2fs queue=%d "
                "timeout=%.1fs",
                source_label(host),
                host,
                delay,
                queue,
                self._max_wait,
            )
            raise UpstreamRateLimited(
                f"{source_label(host)} 限速排队超上限"
                f"（需等 {delay:.2f}s > {self._max_wait:.1f}s，host={host}）"
            )
        logger.debug(
            "event=upstream.rate_limited source=%s host=%s waited=%.3fs queue=%d",
            source_label(host),
            host,
            delay,
            queue,
        )
        await self._sleep(delay)


class RateLimitTransport(httpx.AsyncBaseTransport):
    """给底层 transport 套一层按 host 的令牌桶；排不上队就不发请求。"""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        limiter: HostRateLimiter,
    ) -> None:
        self._inner = inner
        self._limiter = limiter

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await self._limiter.acquire(request.url.host or "")
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()
