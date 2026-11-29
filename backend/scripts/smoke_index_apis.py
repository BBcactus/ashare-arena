"""指数读接口冒烟：`/market/indexes`、`/market/index/{key}/kline`、`/market/index/{key}/minute`。

跑法（后端目录下，DB 可用时走库、不可用时接口自己给 gap）：

    python -m scripts.smoke_index_apis            # 走本地配置的 DATABASE_URL
    python -m scripts.smoke_index_apis --upstream # 额外直连东财，验证分时上游根数

两件事：
1. 三个接口在「库空 / 库有数据」两种情况下都必须是 200（缺数据进 `gap`，不是 500）；
2. 分时接口的实测根数（1 分钟只有当天 240 根左右、5 分钟约 20 个交易日）——写进交付报告。
"""
from __future__ import annotations

import argparse
import asyncio
import sys

import httpx

from app.main import app

_API = "/api/v1/market"
_TRUNCATE = 1200


def _print(title: str, response: httpx.Response) -> None:
    body = response.text
    if len(body) > _TRUNCATE:
        body = f"{body[:_TRUNCATE]}…（截断，共 {len(response.text)} 字符）"
    print(f"\n=== {title} -> {response.status_code} ===")
    print(body)


async def _web_smoke() -> int:
    from app.core.config import settings
    from app.marketdata.infrastructure.container import MarketDataContainer

    exit_code = 0
    # `ASGITransport` 不跑 lifespan，容器要按 conftest 的最小装配自己起（只起行情容器）。
    marketdata = MarketDataContainer(settings)
    await marketdata.start()
    app.state.marketdata = marketdata
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://smoke") as client:
            calls = [
                ("indexes all", f"{_API}/indexes"),
                ("indexes cn", f"{_API}/indexes?group=cn"),
                ("kline sh", f"{_API}/index/sh/kline?count=3"),
                ("kline 100.HSI", f"{_API}/index/100.HSI/kline?count=3"),
                ("minute sh 1m", f"{_API}/index/sh/minute?granularity=1"),
                ("minute sh 5m", f"{_API}/index/sh/minute?granularity=5&count=16"),
                ("minute 100.HSI (外盘)", f"{_API}/index/100.HSI/minute"),
                ("overseas count=520", f"{_API}/overseas?count=520"),
            ]
            for title, url in calls:
                response = await client.get(url)
                _print(title, response)
                if response.status_code != 200:
                    exit_code = 1

            # 分时根数单独数一遍，报告要贴。
            for granularity in (1, 5):
                response = await client.get(
                    f"{_API}/index/sh/minute?granularity={granularity}"
                )
                payload = response.json().get("data", {})
                fact = payload.get("fact") or {}
                print(
                    f"\n[计数] sh {granularity} 分钟：{fact.get('count')} 根，"
                    f"klt={fact.get('klt')}，gap={payload.get('gap')!r}"
                )
    finally:
        await marketdata.stop()
    return exit_code


async def _upstream_smoke() -> int:
    """直连东财验证 `get_index_minute_bars`（secid 走指数目录，不是个股）。"""
    from app.marketdata.infrastructure.eastmoney import EastmoneyAdapter
    from app.shared.infra.cache import TTLCache

    exit_code = 0
    async with httpx.AsyncClient(timeout=15) as client:
        adapter = EastmoneyAdapter(client, cache=TTLCache())
        for key in ("sh", "sh50", "zza50", "100.HSI", "124.HSTECH", "104.CN00Y"):
            for klt in (1, 5):
                try:
                    bars = await adapter.get_index_minute_bars(key, klt=klt, count=240)
                except Exception as exc:  # noqa: BLE001 - 冒烟只报事实
                    print(f"[上游] {key} klt={klt} 失败：{exc}")
                    exit_code = 1
                    continue
                first = bars[0].bar_time.isoformat() if bars else None
                last = bars[-1].bar_time.isoformat() if bars else None
                print(
                    f"[上游] {key} klt={klt}: {len(bars)} 根"
                    f"{f'（{first} → {last}）' if bars else ''}"
                )
    return exit_code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--upstream", action="store_true", help="额外直连东财验证分时上游根数"
    )
    args = parser.parse_args()
    exit_code = asyncio.run(_web_smoke())
    if args.upstream:
        exit_code |= asyncio.run(_upstream_smoke())
    print(f"\nexit_code={exit_code}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
