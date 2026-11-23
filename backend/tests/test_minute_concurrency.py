"""东财分钟线的进程内并发闸：同一时刻最多 MINUTE_MAX_CONCURRENCY 条在飞（item 140）。

为什么要这道闸：分时是 agent 的高频工具，多个 agent 同时刷分时会把上游打成并发洪峰，
东财对并发很敏感——超出时会直接 reset/限流。reset 本身只该让「这一次调用」变成 gap，
但如果同时几十条连接一起被 reset，事件循环会被大量异常与重连拖慢，看起来就像整台后端卡住。
"""

from __future__ import annotations

import asyncio
import json

import httpx

from app.marketdata.infrastructure.eastmoney import (
    MINUTE_MAX_CONCURRENCY,
    EastmoneyAdapter,
)

KLINE_PAYLOAD = {
    "data": {
        "code": "600000",
        "market": 1,
        "name": "浦发银行",
        "klines": [
            "2026-11-20 09:35,10.00,10.05,10.06,9.98,1200,1200000.00,0.50,0.50,0.10,0.08",
        ],
    }
}


async def test_minute_requests_are_capped_in_flight() -> None:
    in_flight = 0
    peak = 0
    lock = asyncio.Lock()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, peak
        async with lock:
            in_flight += 1
            peak = max(peak, in_flight)
        await asyncio.sleep(0.05)
        async with lock:
            in_flight -= 1
        return httpx.Response(200, text=json.dumps(KLINE_PAYLOAD))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)
    adapter = EastmoneyAdapter(client, install_edge=False)
    try:
        await asyncio.gather(
            *(
                adapter.get_minute_bars("600000", klt=5, count=10)
                for _ in range(MINUTE_MAX_CONCURRENCY * 3)
            )
        )
    finally:
        await client.aclose()

    assert peak == MINUTE_MAX_CONCURRENCY
