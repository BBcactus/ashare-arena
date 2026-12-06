"""管理后台手动探活：竞价端点按源能力分派（窄探 vs 整市场）。

只覆盖 `MarketDatasourceProber._probe_auction` 一条口径：
`fetch_auction` 接受 `codes` 就只打样例 2 只，不接受就保持整市场一次拉取。
其余端点探活的形状由 `tests/test_admin_datasources.py` 的 FakeProber 覆盖。
"""
from __future__ import annotations

from datetime import date
from typing import Any, cast

import httpx
import pytest

from app.marketdata.infrastructure.sina_auction import SinaAuctionAdapter
from app.system.infrastructure.datasource_probe import (
    AUCTION_PROBE_CODES,
    MarketDatasourceProber,
)


def _line_for(code: str) -> str:
    return (
        f'var hq_str_{code}="测试股,10.170,10.260,10.320,10.380,10.100,10.320,'
        f"10.330,53959508,554742907.000,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,"
        f'2026-12-02,09:25:00,00";'
    )


class _Market:
    def __init__(self, auction_source: Any) -> None:
        self.auction_source = auction_source


@pytest.mark.asyncio
async def test_probe_auction_narrows_when_source_accepts_codes() -> None:
    seen: list[list[str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        symbols = request.url.path.rsplit("/list=", 1)[-1].split(",")
        seen.append(symbols)
        return httpx.Response(
            200, content="\n".join(_line_for(s) for s in symbols).encode("gbk")
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    # 适配器里配了全市场代码，探活必须只打样例，不碰这份清单。
    sina = SinaAuctionAdapter(client, codes=[f"60{i:04d}" for i in range(300)])
    market = cast(Any, _Market(sina))
    prober = MarketDatasourceProber(market)

    sample = await prober._probe_auction(market, date(2026, 12, 2))

    assert seen == [["sh600519", "sz300750"]]
    assert AUCTION_PROBE_CODES == ("600519", "300750")
    assert sample == "竞价快照 2 条（样例 600519/300750）"


@pytest.mark.asyncio
async def test_probe_auction_keeps_full_market_for_sources_without_codes() -> None:
    calls = 0

    class _FullMarketAuction:
        async def fetch_auction(self) -> list[object]:
            nonlocal calls
            calls += 1
            return [object()]

    source = _FullMarketAuction()
    market = cast(Any, _Market(source))
    prober = MarketDatasourceProber(market)

    sample = await prober._probe_auction(market, date(2026, 12, 2))

    assert calls == 1
    assert sample == "竞价快照 1 条（源站整市场一次拉取）"


@pytest.mark.asyncio
async def test_probe_auction_behind_star_args_facade_stays_full_market() -> None:
    """生产 `auction_source` 是 SwitchablePort：代理签名 (*args, **kwargs)。

    签名分派看不到 `codes`，所以线上仍整市场——锁住这个已知边界（见模块 docstring），
    避免有人以为改这里就能在线上收窄。
    """
    seen: list[list[str] | None] = []

    class _NarrowableSource:
        async def fetch_auction(self, codes: list[str] | None = None) -> list[object]:
            seen.append(codes)
            return [object()]

    class _StarArgsFacade:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __getattr__(self, item: str) -> Any:
            attr = getattr(self._inner, item)

            async def _call(*args: Any, **kwargs: Any) -> Any:
                return await attr(*args, **kwargs)

            return _call

    source = _StarArgsFacade(_NarrowableSource())
    market = cast(Any, _Market(source))
    prober = MarketDatasourceProber(market)

    sample = await prober._probe_auction(market, date(2026, 12, 2))

    assert seen == [None]
    assert sample == "竞价快照 1 条（源站整市场一次拉取）"
