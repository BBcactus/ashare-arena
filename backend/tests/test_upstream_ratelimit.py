"""上游按 host 令牌桶限速（item 327，2026-11-30 东财封禁事故的第二道整改）。

钉住四条语义：

1. 同一 host 超过速率后被**延后**而不是直接失败（令牌桶按 rate 匀速补，
   预留式排队：每个请求睡自己那一拍）；
2. 排队上限（`max_wait`）被突破 → `UpstreamRateLimited`
   （`httpx.ConnectError` 子类，适配器现有降级链自动生效），并记
   `event=upstream.rate_limited`；
3. 不同 host 各自独立桶，东财的桶满了不拖慢腾讯；`rate=0` 关闭限速；
4. 与熔断协同：冷却期短路发生在限速器**外层**（不取令牌、不等待）；
   限速超时是「我们主动没发」，不记熔断失败（否则高负载自激熔断）。

并发速率用**真实时钟**认证（虚拟时钟下并发睡眠是「求和」而非「取 max」，
量不出真实速率）：50 个并发在 rate=500 下必须真的耗时 ≈ 49/500 秒。
"""
from __future__ import annotations

import asyncio
import logging
import time

import httpx
import pytest

from app.marketdata.infrastructure.circuit import (
    CircuitBreakerTransport,
    SourceCircuitBreaker,
    SourceCoolingDown,
)
from app.marketdata.infrastructure.eastmoney import EastmoneyAdapter
from app.marketdata.infrastructure.ratelimit import (
    HostRateLimiter,
    RateLimitTransport,
    TokenBucket,
    UpstreamRateLimited,
)
from app.marketdata.infrastructure.transport import build_client
from app.shared.kernel.errors import DataUnavailable


class _Clock:
    """可注入的假时钟；配合假 sleep 让等待变成虚拟时间。"""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _limiter(**kwargs) -> tuple[HostRateLimiter, _Clock]:
    clock = _Clock()

    async def sleep(seconds: float) -> None:
        # 假睡眠：推进虚拟时钟并让出事件循环（并发用例靠它交错）
        clock.advance(seconds)
        await asyncio.sleep(0)

    return HostRateLimiter(clock=clock, sleep=sleep, **kwargs), clock


# ---------------------------------------------------------------- 令牌桶


def test_token_bucket_refills_linearly():
    clock = _Clock()
    bucket = TokenBucket(rate=2.0, burst=2, clock=clock)

    assert bucket.reserve() == 0.0  # 满桶
    assert bucket.reserve() == 0.0
    assert bucket.reserve() == pytest.approx(0.5)  # 预支 1 个：还差 0.5s

    clock.advance(1.0)  # 2 个令牌补回，先还欠账
    assert bucket.reserve() == 0.0
    assert bucket.reserve() == pytest.approx(0.5)

    # 空闲再久也不会超过容量：最多补回 burst 个
    clock.advance(60)
    assert bucket.reserve() == 0.0
    assert bucket.reserve() == 0.0
    assert bucket.reserve() == pytest.approx(0.5)


# ---------------------------------------------------------------- 限速器语义


async def test_same_host_is_delayed_not_failed():
    limiter, clock = _limiter(rate=2.0, burst=2, max_wait=5.0)

    await limiter.acquire("push2.eastmoney.com")
    await limiter.acquire("push2.eastmoney.com")
    assert clock.now == 0.0  # 桶里还有令牌，零等待

    await limiter.acquire("push2.eastmoney.com")
    assert clock.now == pytest.approx(0.5)  # 第三个等 0.5s，成功而非失败


async def test_wait_timeout_raises_and_logs(caplog: pytest.LogCaptureFixture):
    limiter, clock = _limiter(rate=1.0, burst=1, max_wait=0.5)
    await limiter.acquire("push2his.eastmoney.com")

    with caplog.at_level(logging.WARNING), pytest.raises(UpstreamRateLimited):
        await limiter.acquire("push2his.eastmoney.com")

    # 排队要等 1.0s > 上限 0.5s：立刻放弃，一个微秒都不睡（不无限阻塞）
    assert clock.now == 0.0
    assert "event=upstream.rate_limited" in caplog.text
    assert "push2his.eastmoney.com" in caplog.text
    assert "queue=" in caplog.text
    # 继承 ConnectError：适配器/fallback 的 except httpx.HTTPError 照旧降级
    assert issubclass(UpstreamRateLimited, httpx.ConnectError)


async def test_hosts_have_independent_buckets():
    limiter, clock = _limiter(rate=1.0, burst=1, max_wait=0.01)

    await limiter.acquire("push2.eastmoney.com")
    await limiter.acquire("qt.gtimg.cn")  # 另一个 host 的桶是满的

    assert clock.now == 0.0


async def test_rate_zero_disables_limiting():
    limiter, clock = _limiter(rate=0.0, burst=1, max_wait=0.0)

    for _ in range(5):
        await limiter.acquire("push2.eastmoney.com")

    assert clock.now == 0.0


# ---------------------------------------------------------------- 并发：实际速率


async def test_concurrent_50_requests_capped_at_configured_rate():
    """并发 50 个请求：假传输计数 + 真实时钟，验证实际放行速率被压在配置值附近。"""
    hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        return httpx.Response(200, json={})

    limiter = HostRateLimiter(rate=500.0, burst=1, max_wait=30.0)
    transport = RateLimitTransport(httpx.MockTransport(handler), limiter)

    started = time.monotonic()
    async with httpx.AsyncClient(transport=transport) as client:
        await asyncio.gather(
            *(client.get("https://push2.eastmoney.com/api/qt/ulist") for _ in range(50))
        )
    elapsed = time.monotonic() - started

    assert hits == 50  # 全部最终发出，没有失败
    # 第一个用掉满桶那 1 个令牌，其余 49 个按 500 req/s 排队 ≈ 0.098s
    assert elapsed >= 49 / 500.0 * 0.9
    observed_rate = 49 / elapsed
    assert 0.7 * 500.0 <= observed_rate <= 1.2 * 500.0


async def test_real_clock_throttles_wall_time():
    """真实时钟兜底：20 个并发在 rate=200/s 下确实耗时 ≈ 19/200 秒。"""
    limiter = HostRateLimiter(rate=200.0, burst=1, max_wait=5.0)
    transport = RateLimitTransport(
        httpx.MockTransport(lambda request: httpx.Response(200)), limiter
    )

    started = time.monotonic()
    async with httpx.AsyncClient(transport=transport) as client:
        await asyncio.gather(
            *(client.get("https://push2.eastmoney.com/api/qt/ulist") for _ in range(20))
        )
    elapsed = time.monotonic() - started

    assert elapsed >= 0.08  # 19/200 = 0.095s
    assert elapsed < 2.0


# ---------------------------------------------------------------- 与熔断协同


async def test_open_circuit_short_circuits_before_taking_token():
    attempts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.host)
        raise httpx.ConnectError("Server disconnected", request=request)

    breaker = SourceCircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
    limiter, clock = _limiter(rate=1.0, burst=1, max_wait=0.01)
    transport = CircuitBreakerTransport(
        RateLimitTransport(httpx.MockTransport(handler), limiter), breaker
    )

    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("https://push2his.eastmoney.com/api/qt/stock/kline/get")
        assert breaker.is_open("push2his.eastmoney.com")

        # 冷却期：熔断在外层直接短路，根本不进限速器
        with pytest.raises(SourceCoolingDown):
            await client.get("https://push2his.eastmoney.com/api/qt/stock/kline/get")

    assert attempts == ["push2his.eastmoney.com"]  # 第二次一个字节都没发
    assert clock.now == 0.0  # 也没有等令牌


async def test_rate_limit_timeout_does_not_trip_circuit_breaker():
    breaker = SourceCircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
    limiter, _clock = _limiter(rate=1.0, burst=1, max_wait=0.01)
    transport = CircuitBreakerTransport(
        RateLimitTransport(
            httpx.MockTransport(lambda request: httpx.Response(200, json={})), limiter
        ),
        breaker,
    )

    async with httpx.AsyncClient(transport=transport) as client:
        assert (
            await client.get("https://push2.eastmoney.com/api/qt/ulist")
        ).status_code == 200
        # 第二个等不到令牌：限速超时是「我们主动没发」，阈值=1 的熔断器也不该打开
        with pytest.raises(UpstreamRateLimited):
            await client.get("https://push2.eastmoney.com/api/qt/ulist")

    assert not breaker.is_open("push2.eastmoney.com")
    breaker.before_call("push2.eastmoney.com")  # 没记账，下一拍照常放行


# ---------------------------------------------------------------- 适配器不重试


async def test_eastmoney_get_json_stops_retrying_when_rate_limited():
    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(request.url.path)
        raise UpstreamRateLimited("限速等待超时")

    adapter = object.__new__(EastmoneyAdapter)
    adapter._base = "https://push2his.eastmoney.com"
    adapter._raw = None
    adapter._retries = 3
    adapter._timeout = 5.0
    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    try:
        with pytest.raises(DataUnavailable):
            await adapter._get_json(
                "https://push2his.eastmoney.com/api/qt/stock/kline/get",
                {"secid": "1.000001"},
                endpoint="stock/kline/get",
            )
    finally:
        await adapter._client.aclose()

    assert len(hits) == 1, "限速超时后再等 3 轮重试没有意义，直接降级"


# ---------------------------------------------------------------- 组装


def test_build_client_stacks_limiter_under_breaker():
    """出口唯一咽喉：熔断在外（冷却短路不取令牌），限速在内（按 host 取令牌）。"""
    client = build_client(
        limiter=HostRateLimiter(), breaker=SourceCircuitBreaker()
    )
    outer = client._transport
    assert isinstance(outer, CircuitBreakerTransport)
    assert isinstance(outer._inner, RateLimitTransport)

    only_limiter = build_client(limiter=HostRateLimiter())
    assert isinstance(only_limiter._transport, RateLimitTransport)


async def test_half_open_rate_block_releases_probe_for_next_request():
    now = [0.0]
    breaker = SourceCircuitBreaker(failure_threshold=1, cooldown_seconds=60, clock=lambda: now[0])
    host = "push2.eastmoney.com"
    breaker.record_failure(host)
    now[0] = 61
    attempts = []

    def handler(request):
        attempts.append(request)
        if len(attempts) == 1:
            raise UpstreamRateLimited("限速等待超时")
        return httpx.Response(200, json={"data": {}})

    async with httpx.AsyncClient(transport=CircuitBreakerTransport(httpx.MockTransport(handler), breaker)) as client:
        with pytest.raises(UpstreamRateLimited):
            await client.get(f"https://{host}/api/qt/ulist")
        assert (await client.get(f"https://{host}/api/qt/ulist")).status_code == 200
    assert len(attempts) == 2 and not breaker.is_open(host)
