"""HTTP 客户端工厂：连接池与传输层重试统一在这里，headers 由调用方给。

为什么单独一层：
- 以前容器建 client 时写死了东财的 `User-Agent` / `Referer`，所有适配器共用。
  别人的源不需要这些，甚至可能因为 Referer 被拒（见 docs/data-source-adapter.md）。
- 现在 client 默认不带任何指纹，适配器在自己每次请求里带自己需要的头；
  需要 client 级默认头的源，用 `headers=` 显式传入。

注意：`httpx` 的 transport 重试只覆盖连接错误，业务重试仍由适配器自己做。

上游封禁（2026-11-30）之后这里多了一层：传 `breaker` 就套上 `CircuitBreakerTransport`，
按 host 熔断——某台边缘连续失败后冷却期内不再发请求，见 `infrastructure/circuit.py`。
传 `limiter` 再套 `RateLimitTransport`：按 host 令牌桶**事前**限速，所有调用方共享
一份配额（见 `infrastructure/ratelimit.py`）。组合顺序是熔断在外、限速在内——
冷却期短路时根本不进限速器，一个令牌都不消耗。
"""
from __future__ import annotations

import httpcore
import httpx

from app.marketdata.infrastructure.circuit import (
    CircuitBreakerTransport,
    SourceCircuitBreaker,
)
from app.marketdata.infrastructure.ratelimit import HostRateLimiter, RateLimitTransport


def _with_network_backend(
    transport: httpx.AsyncHTTPTransport,
    limits: httpx.Limits,
    network_backend: httpcore.AsyncNetworkBackend,
) -> httpx.AsyncHTTPTransport:
    """把 httpx 自带 transport 的连接池换成带自定义网络后端的池。

    httpx 0.29 的 `AsyncHTTPTransport` 没有暴露 `network_backend` 参数，但它内部就是建
    一个 `httpcore.AsyncConnectionPool`；这里用同一个池类重建一次，SSL 上下文沿用原件
    （`verify=` / 系统 CA / `trust_env` 的行为不变）。用途见 `pinned_backend.py`。
    """
    pool = httpcore.AsyncConnectionPool(
        ssl_context=getattr(transport._pool, "_ssl_context", None),
        max_connections=limits.max_connections,
        max_keepalive_connections=limits.max_keepalive_connections,
        keepalive_expiry=limits.keepalive_expiry,
        http1=True,
        http2=False,
        retries=1,
        network_backend=network_backend,
    )
    transport._pool = pool
    return transport


DEFAULT_MAX_CONNECTIONS = 20
DEFAULT_MAX_KEEPALIVE_CONNECTIONS = 10
DEFAULT_KEEPALIVE_EXPIRY = 30.0


def build_client(
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
    max_connections: int = DEFAULT_MAX_CONNECTIONS,
    max_keepalive_connections: int = DEFAULT_MAX_KEEPALIVE_CONNECTIONS,
    keepalive_expiry: float = DEFAULT_KEEPALIVE_EXPIRY,
    breaker: SourceCircuitBreaker | None = None,
    limiter: HostRateLimiter | None = None,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
) -> httpx.AsyncClient:
    """建一个共享 `httpx.AsyncClient`。

    - `headers`：client 级默认头；不传就是空（适配器应在请求里带自己的头）。
    - `timeout`：请求未显式指定 timeout 时的兜底值（现有适配器都会显式传）。
    - `breaker`：源级熔断器；所有走这个 client 的适配器共用一份计数。
    - `limiter`：源级限速器；按目标 host 取令牌，所有调用方共用一份桶。
    - `network_backend`：连接层后端；传 `PinnedNetworkBackend` 才会钉东财边缘 IP
      （与事件循环无关，uvloop 下同样生效）。
    """
    limits = httpx.Limits(
        max_connections=max_connections,
        max_keepalive_connections=max_keepalive_connections,
        keepalive_expiry=keepalive_expiry,
    )
    transport: httpx.AsyncBaseTransport = httpx.AsyncHTTPTransport(
        retries=1, limits=limits
    )
    if network_backend is not None:
        transport = _with_network_backend(transport, limits, network_backend)
    if limiter is not None:
        transport = RateLimitTransport(transport, limiter)
    if breaker is not None:
        # 熔断必须在外层：冷却期直接短路，不进入限速器、不消耗令牌
        transport = CircuitBreakerTransport(transport, breaker)
    return httpx.AsyncClient(
        transport=transport,
        headers=headers or {},
        timeout=timeout,
    )
