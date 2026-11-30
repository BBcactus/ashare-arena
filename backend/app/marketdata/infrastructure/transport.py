"""HTTP 客户端工厂：连接池与传输层重试统一在这里，headers 由调用方给。

为什么单独一层：
- 以前容器建 client 时写死了东财的 `User-Agent` / `Referer`，所有适配器共用。
  别人的源不需要这些，甚至可能因为 Referer 被拒（见 docs/data-source-adapter.md）。
- 现在 client 默认不带任何指纹，适配器在自己每次请求里带自己需要的头；
  需要 client 级默认头的源，用 `headers=` 显式传入。

注意：`httpx` 的 transport 重试只覆盖连接错误，业务重试仍由适配器自己做。

上游封禁（2026-11-30）之后这里多了一层：传 `breaker` 就套上 `CircuitBreakerTransport`，
按 host 熔断——某台边缘连续失败后冷却期内不再发请求，见 `infrastructure/circuit.py`。
"""
from __future__ import annotations

import httpx

from app.marketdata.infrastructure.circuit import (
    CircuitBreakerTransport,
    SourceCircuitBreaker,
)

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
) -> httpx.AsyncClient:
    """建一个共享 `httpx.AsyncClient`。

    - `headers`：client 级默认头；不传就是空（适配器应在请求里带自己的头）。
    - `timeout`：请求未显式指定 timeout 时的兜底值（现有适配器都会显式传）。
    - `breaker`：源级熔断器；所有走这个 client 的适配器共用一份计数。
    """
    limits = httpx.Limits(
        max_connections=max_connections,
        max_keepalive_connections=max_keepalive_connections,
        keepalive_expiry=keepalive_expiry,
    )
    base: httpx.AsyncBaseTransport = httpx.AsyncHTTPTransport(retries=1, limits=limits)
    transport = CircuitBreakerTransport(base, breaker) if breaker is not None else base
    return httpx.AsyncClient(
        transport=transport,
        headers=headers or {},
        timeout=timeout,
    )
