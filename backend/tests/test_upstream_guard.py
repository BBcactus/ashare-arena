"""上游压力防线：指数报价合批缓存、源级熔断、腾讯主备 host。

背景（2026-11-30 东财封禁）：顶栏 `/market/index-snapshot` 的实时补齐曾按指数
逐只拉 `kline/get count=2`，失败还 ×3 重试；一个浏览器一分钟能打 100+ 次上游 K 线。
这份用例钉住三条防线：

1. `IndexQuoteCache`：一条 10s 拍只打**一次** `ulist`，顶栏（6 个）与行情页（14 个）
   共享，键是单个 secid；
2. `SourceCircuitBreaker` / `CircuitBreakerTransport`：同一 host 连续失败后冷却，
   冷却期内一个字节都不发，`_get_json` 也不再空转重试；
3. 腾讯日线主备双 host：`web.ifzq.gtimg.cn` 501 时切 `proxy.finance.qq.com` 并粘住。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal

import httpx
import pytest

from app.marketdata.application.search import INDEX_LABELS, GetIndexSnapshot
from app.marketdata.domain.models import IndexQuote
from app.marketdata.infrastructure.circuit import (
    CircuitBreakerTransport,
    SourceCircuitBreaker,
    SourceCoolingDown,
    source_label,
)
from app.marketdata.infrastructure.eastmoney import EastmoneyAdapter
from app.marketdata.infrastructure.index_quotes import IndexQuoteCache
from app.marketdata.infrastructure.tencent import (
    TENCENT_HOST_STICKY,
    TENCENT_KLINE_HOSTS,
    TencentAdapter,
)
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ

MOMENT = datetime(2026, 11, 30, 10, 0, tzinfo=CN_TZ)


def _quote(secid: str, price: str = "3550") -> IndexQuote:
    return IndexQuote(
        secid=secid,
        code=secid.split(".", 1)[-1],
        name="上证指数",
        price=Decimal(price),
        change_pct=Decimal("0.014286"),
        prev_close=Decimal(3500),
        high=Decimal(3560),
        low=Decimal(3480),
        amount=Decimal(1000000),
        as_of=MOMENT,
        ingested_at=MOMENT,
        open=Decimal(3510),
    )


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _Upstream:
    """假的 `fetch_index_quotes`：记次数、按 secid 回报价，可切换成失败。"""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[list[str]] = []
        self.fail = fail

    async def __call__(self, secids: list[str]) -> dict[str, IndexQuote]:
        self.calls.append(list(secids))
        if self.fail:
            raise DataUnavailable("东财接口不可用: ulist.np/get（Server disconnected）")
        return {secid: _quote(secid) for secid in secids}


# ---------------------------------------------------------------- 合批缓存


async def test_ticker_and_market_page_share_one_upstream_call_per_tick():
    clock = _Clock()
    upstream = _Upstream()
    cache = IndexQuoteCache(
        upstream, prefetch=["1.000001", "0.399001", "1.000300"], clock=clock
    )

    first = await cache.get(["1.000001"])
    second = await cache.get(["1.000001", "0.399001", "1.000300"])

    assert first.keys() == {"1.000001"}
    assert second.keys() == {"1.000001", "0.399001", "1.000300"}
    # 两个调用方在同一 10s 拍里只打一次上游，且这次就按 prefetch 取了全集
    assert upstream.calls == [["1.000001", "0.399001", "1.000300"]]
    assert cache.fetches == 1


async def test_cache_expires_after_ttl_and_refetches_once():
    clock = _Clock()
    upstream = _Upstream()
    cache = IndexQuoteCache(upstream, ttl=10.0, clock=clock)

    await cache.get(["1.000001"])
    clock.advance(9.9)
    await cache.get(["1.000001"])
    clock.advance(0.2)
    await cache.get(["1.000001"])

    assert cache.fetches == 2


async def test_failed_refresh_serves_old_quote_inside_grace_then_drops_it():
    clock = _Clock()
    upstream = _Upstream()
    cache = IndexQuoteCache(upstream, ttl=10.0, grace_seconds=30.0, clock=clock)

    assert (await cache.get(["1.000001"]))["1.000001"].price == _quote("1.000001").price
    upstream.fail = True
    clock.advance(11)  # 过期但还在宽限期
    assert "1.000001" in await cache.get(["1.000001"])
    clock.advance(40)  # 超过宽限期：宁可没有，也不冒充实时
    assert await cache.get(["1.000001"]) == {}
    assert cache.fetches == 3


# ---------------------------------------------------------------- 源级熔断


def test_breaker_opens_per_host_and_suppresses_without_network():
    clock = _Clock()
    breaker = SourceCircuitBreaker(failure_threshold=3, cooldown_seconds=60.0, clock=clock)

    for _ in range(3):
        breaker.record_failure("push2his.eastmoney.com")

    assert breaker.is_open("push2his.eastmoney.com")
    assert not breaker.is_open("push2.eastmoney.com")  # 另一个边缘不连坐
    with pytest.raises(SourceCoolingDown):
        breaker.before_call("push2his.eastmoney.com")

    clock.advance(61)
    breaker.before_call("push2his.eastmoney.com")  # 冷却期满放一个探针
    with pytest.raises(SourceCoolingDown):
        breaker.before_call("push2his.eastmoney.com")
    breaker.record_success("push2his.eastmoney.com")
    assert not breaker.is_open("push2his.eastmoney.com")
    breaker.before_call("push2his.eastmoney.com")


def test_breaker_reopens_when_probe_fails():
    clock = _Clock()
    breaker = SourceCircuitBreaker(failure_threshold=2, cooldown_seconds=60.0, clock=clock)
    breaker.record_failure("push2his.eastmoney.com")
    breaker.record_failure("push2his.eastmoney.com")
    clock.advance(60)
    breaker.before_call("push2his.eastmoney.com")
    breaker.record_failure("push2his.eastmoney.com")

    assert breaker.is_open("push2his.eastmoney.com")
    assert breaker.cooldown_remaining("push2his.eastmoney.com") == pytest.approx(60.0)


async def test_transport_records_status_failures_and_short_circuits():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(501)

    inner = httpx.MockTransport(handler)
    breaker = SourceCircuitBreaker(failure_threshold=2, cooldown_seconds=60.0)
    transport = CircuitBreakerTransport(inner, breaker)

    async with httpx.AsyncClient(transport=transport) as client:
        for _ in range(2):
            await client.get("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get")
        with pytest.raises(SourceCoolingDown):
            await client.get("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get")

    assert seen == ["web.ifzq.gtimg.cn", "web.ifzq.gtimg.cn"]  # 第三次没发出去
    assert source_label("web.ifzq.gtimg.cn") == "tencent"


async def test_eastmoney_get_json_stops_retrying_while_cooling_down():
    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(request.url.path)
        raise httpx.ConnectError("Server disconnected", request=request)

    breaker = SourceCircuitBreaker(failure_threshold=3, cooldown_seconds=60.0)
    adapter = object.__new__(EastmoneyAdapter)
    adapter._base = "https://push2his.eastmoney.com"
    adapter._raw = None
    adapter._retries = 3
    adapter._timeout = 5.0
    adapter._client = httpx.AsyncClient(
        transport=CircuitBreakerTransport(httpx.MockTransport(handler), breaker)
    )

    try:
        with pytest.raises(DataUnavailable):
            await adapter._get_json(
                "https://push2his.eastmoney.com/api/qt/stock/kline/get",
                {"secid": "1.000001"},
                endpoint="stock/kline/get",
            )
        assert len(hits) == 3  # 首调用把阈值打满

        with pytest.raises(DataUnavailable):
            await adapter._get_json(
                "https://push2his.eastmoney.com/api/qt/stock/kline/get",
                {"secid": "1.000001"},
                endpoint="stock/kline/get",
            )
        assert len(hits) == 3, "冷却期内一个字节都不该发"
    finally:
        await adapter._client.aclose()


# ---------------------------------------------------------------- 快照合批


async def test_index_snapshot_asks_live_once_for_all_six_indexes():
    """顶栏快照：6 个指数**一次**批量 ulist，不再逐只拉 kline/count=2（事故主源）。"""

    class _Repo:
        async def latest_index_bars(self, codes):
            return {
                key: [
                    {
                        "code": key,
                        "trade_date": datetime(2026, 11, 27).date(),
                        "open": Decimal(3450),
                        "high": Decimal(3460),
                        "low": Decimal(3440),
                        "close": Decimal(3455),
                        "change_pct": None,
                    }
                ]
                for key in codes
            }

        async def latest_overseas(self):
            return []

    @asynccontextmanager
    async def scope():
        yield _Repo()

    calls: list[list[str]] = []

    async def live(secids):
        calls.append(list(secids))
        return {secid: _quote(secid) for secid in secids}

    result = await GetIndexSnapshot(scope, live=live).execute(now=MOMENT)

    assert len(calls) == 1, "一轮快照只能打一次上游"
    assert len(calls[0]) == len(INDEX_LABELS)
    item = result.fact["indexes"][0]
    assert item["source"] == "live"
    assert item["open"] == 3510.0  # 东财 f17：开盘价不再缺席
    assert item["price"] == 3550.0
    # change 用库内前一根（3455）算，但 change_pct 优先用上游给的比例
    assert item["change_pct"] == pytest.approx(0.0143, abs=1e-4)


# ---------------------------------------------------------------- 腾讯主备


def _tencent_client(rows: list[list], *, primary_status: int) -> tuple[httpx.AsyncClient, list[str]]:
    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(request.url.host)
        if request.url.host == "web.ifzq.gtimg.cn":
            return httpx.Response(primary_status)
        return httpx.Response(200, json={"data": {"sz000001": {"day": rows}}})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), hits


async def test_tencent_kline_falls_back_to_proxy_host_and_sticks():
    clock = _Clock()
    client, hits = _tencent_client(
        [["2026-11-27", "10.0", "10.5", "10.6", "9.9", "1000"]], primary_status=501
    )
    adapter = TencentAdapter(client, clock=clock)
    try:
        bars = await adapter.get_kline_daily("000001", count=2)
        assert bars and bars[0].close == 10.5

        clock.advance(5)
        await adapter.get_kline_daily("000001", count=2)
    finally:
        await client.aclose()

    # 第一次先撞主 host 再切备；之后粘在备上，不再每拍白打一次 501
    assert hits == ["web.ifzq.gtimg.cn", "proxy.finance.qq.com", "proxy.finance.qq.com"]

    clock.advance(TENCENT_HOST_STICKY + 1)
    assert adapter._host_order()[0] == TENCENT_KLINE_HOSTS[0]


async def test_tencent_kline_raises_when_both_hosts_fail():
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(501))
    )
    adapter = TencentAdapter(client)
    try:
        with pytest.raises(DataUnavailable) as excinfo:
            await adapter.get_kline_daily("000001", count=2)
    finally:
        await client.aclose()
    assert "主备均不可用" in str(excinfo.value)


async def test_eastmoney_business_rejection_is_a_gap_without_retry():
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"rc": 102, "data": None})
    adapter = object.__new__(EastmoneyAdapter)
    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter._retries, adapter._timeout, adapter._raw = 3, 5, None
    try:
        with pytest.raises(DataUnavailable, match="rc=102"):
            await adapter._get_json("https://push2his.eastmoney.com/api/qt/stock/kline/get", {}, endpoint="stock/kline/get")
    finally:
        await adapter._client.aclose()
    assert len(requests) == 1
