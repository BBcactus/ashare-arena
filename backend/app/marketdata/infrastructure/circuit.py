"""上游源级熔断：同一个 host 连续失败后冷却一段时间，冷却期内不发网络请求。

为什么放在传输层（2026-11-30 东财封禁事故）：
- 封禁的表现是 `push2` / `push2his` 直接 `Server disconnected`，而适配器对每次失败
  还要重试 3 次、下一拍前端轮询（10s）再重试一遍——请求量越滚越大。本机实测单浏览器
  60 秒对上游发 162 次请求，越试越像攻击，只会延长封禁。
- 熔断按 **host** 计数，不是按源名：东财 `push2`（`ulist` 还活着）与 `push2his`
  （`kline/get` 被 reset）是两个不同的边缘，一个坏不该连坐另一个。
- 计数在传输层意味着**所有适配器一次覆盖**（东财 / 腾讯 / 新浪 / 插件源），不必给每个
  port 加代理层，也不可能漏掉某条调用路径。

语义：
- 连续失败 `failure_threshold` 次 → 该 host 冷却 `cooldown_seconds`；
- 冷却期内 `before_call` 直接抛 `SourceCoolingDown`（`httpx.ConnectError` 子类，
  适配器现有的 `except httpx.HTTPError` 降级路径照常生效），**一个字节都不发**；
- 冷却期满放**一个**探针：成功清零并恢复，失败立即重新冷却（half-open）；
- 日志带 `event=upstream.cooling_down` / `upstream.recovered`，冷却期内的每次拦截
  只在 debug 记一条，不刷屏。
- 与限速（`ratelimit.py`）的分工：限速是**事前**（按 host 令牌桶，掐住扇出），熔断是
  **事后**（连挂 N 次才冷却）。两者都是「我们主动没发请求」，都继承 `UpstreamBlocked`
  且都不记熔断失败——否则限速越严，越容易把上游判死。
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable

import httpx

logger = logging.getLogger(__name__)

DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_COOLDOWN_SECONDS = 60.0
#: 一次重试链（适配器 3 次 × transport 自身 1 次）通常在几百毫秒内跑完，
#: 阈值 3 足以区分「偶发抖动」和「这个边缘对本机不可用」。
#: 限流 429 与**所有 5xx** 都算源不可用——腾讯 `web.ifzq.gtimg.cn` 对部分出口直接
#: 回 501，只挡 502/503/504 会把 501 当成「边缘活着」，白打每一拍。
_HTTP_FAILURE_STATUS = frozenset({429, 500, 501, 502, 503, 504, 505, 507, 508})


class UpstreamBlocked(httpx.ConnectError):
    """上游闸门主动拦截：本次请求一个字节都没发出去。

    继承 `httpx.ConnectError` 是刻意的——适配器与 fallback 链路已有的
    `except httpx.HTTPError` 分支会自动把它降级成 `DataUnavailable`/日线，
    不需要逐个改捕获；需要「别再重试」的地方再单独识别（见 `ratelimit`）。

    两个子类区分原因：`SourceCoolingDown`（熔断冷却中）/ `UpstreamRateLimited`
    （限速等待超时，见 `infrastructure/ratelimit.py`）。共同点是**我们主动没发**，
    所以 `CircuitBreakerTransport` 不把它们记成上游失败——否则高负载会自己把
    熔断器打开，形成「限速 → 记失败 → 熔断 → 更久不可用」的自激。
    """


class SourceCoolingDown(UpstreamBlocked):
    """该上游正在冷却：没有发请求就失败（详见模块 docstring）。"""


def source_label(host: str) -> str:
    """host → 数据源名（只用于日志与排查，不参与熔断键）。"""
    if "eastmoney" in host:
        return "eastmoney"
    if "gtimg" in host or host.endswith("qq.com"):
        return "tencent"
    if "sina" in host:
        return "sina"
    if "10jqka" in host:
        return "ths"
    return host


class SourceCircuitBreaker:
    """按 key（host）计数的连续失败熔断器。时钟可注入，便于测试。"""

    def __init__(
        self,
        *,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._threshold = max(1, failure_threshold)
        self._cooldown = cooldown_seconds
        self._clock = clock
        self._failures: dict[str, int] = {}
        self._open_until: dict[str, float] = {}
        #: 冷却期满后正在放行的那一个探针（防止到期瞬间整批请求同时涌出去）
        self._probing: set[str] = set()

    # ---------------------------------------------------------------- 查询
    def is_open(self, key: str) -> bool:
        until = self._open_until.get(key)
        return until is not None and self._clock() < until

    def cooldown_remaining(self, key: str) -> float:
        until = self._open_until.get(key)
        return max(0.0, (until or 0.0) - self._clock())

    def before_call(self, key: str) -> None:
        """发请求前的闸门：冷却中直接抛，不发一个字节；开放期放一个探针。"""
        until = self._open_until.get(key)
        if until is None:
            return
        if self._clock() < until:
            logger.debug(
                "event=upstream.suppressed source=%s remaining=%.0fs",
                source_label(key),
                self.cooldown_remaining(key),
            )
            raise SourceCoolingDown(
                f"{source_label(key)} 冷却中（{self.cooldown_remaining(key):.0f}s 后重试）"
            )
        if key in self._probing:
            raise SourceCoolingDown(f"{source_label(key)} 探针未回，暂不放行")
        self._probing.add(key)

    # ---------------------------------------------------------------- 记账
    def record_success(self, key: str) -> None:
        self._probing.discard(key)
        self._failures.pop(key, None)
        if self._open_until.pop(key, None) is not None:
            logger.info("event=upstream.recovered source=%s", source_label(key))

    def release_probe(self, key: str) -> None:
        """限速器等内层闸门未发请求时，归还半开探针，避免永久卡住。"""
        self._probing.discard(key)

    def record_failure(self, key: str) -> None:
        self._probing.discard(key)
        count = self._failures.get(key, 0) + 1
        self._failures[key] = count
        if count < self._threshold:
            return
        # 已在冷却中（half-open 探针又失败 / 并发多路同时失败）只续期，不重复刷日志。
        already = self.is_open(key)
        self._open_until[key] = self._clock() + self._cooldown
        if not already:
            logger.warning(
                "event=upstream.cooling_down source=%s host=%s failures=%d cooldown=%.0fs",
                source_label(key),
                key,
                count,
                self._cooldown,
            )


class CircuitBreakerTransport(httpx.AsyncBaseTransport):
    """给现有 transport 套一层熔断：按 host 计数，冷却期短路。"""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        breaker: SourceCircuitBreaker,
    ) -> None:
        self._inner = inner
        self._breaker = breaker

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        key = request.url.host or ""
        self._breaker.before_call(key)
        try:
            response = await self._inner.handle_async_request(request)
        except UpstreamBlocked:
            # 内层闸门（限速等待超时）主动没发请求：不是上游故障，不记账、不触发熔断
            self._breaker.release_probe(key)
            raise
        except BaseException:
            # 任何异常（含取消）都要把失败记上并交还探针，否则该 host 会被永久卡住
            self._breaker.record_failure(key)
            raise
        if response.status_code in _HTTP_FAILURE_STATUS:
            self._breaker.record_failure(key)
        else:
            # 4xx（除 429）说明边缘活着、是请求本身的问题：不该拖累整个源。
            self._breaker.record_success(key)
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()
