"""marketdata 依赖组装：一次创建 client / adapters / 用例。

- client 与 raw_store 由容器持有，lifespan 里 start / stop；
- 用例只依赖 Port，换数据源只改这里。
"""
from __future__ import annotations

import httpx

from app.core.config import Settings
from app.marketdata.application.get_quote import GetDepth, GetIndexKline, GetKline, GetQuote
from app.marketdata.application.get_ranking import GetRanking
from app.marketdata.application.get_snapshot import GetDragonTiger, GetSectorFlow, GetZtPool
from app.marketdata.infrastructure.eastmoney import EastmoneyAdapter, EastmoneyCalendarAdapter
from app.marketdata.infrastructure.tencent import TencentAdapter
from app.shared.infra.cache import TTLCache
from app.shared.infra.raw_store import RawStore


class MarketDataContainer:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: httpx.AsyncClient | None = None

        self.cache = TTLCache()
        self.raw_store = RawStore(
            settings.raw_store_dir, enabled=settings.raw_store_enabled
        )
        self.eastmoney: EastmoneyAdapter | None = None
        self.tencent: TencentAdapter | None = None
        self.calendar: EastmoneyCalendarAdapter | None = None

        self.get_quote: GetQuote | None = None
        self.get_depth: GetDepth | None = None
        self.get_kline: GetKline | None = None
        self.get_index_kline: GetIndexKline | None = None
        self.get_zt_pool: GetZtPool | None = None
        self.get_dragon_tiger: GetDragonTiger | None = None
        self.get_sector_flow: GetSectorFlow | None = None
        self.get_ranking: GetRanking | None = None

    async def start(self) -> None:
        if self._client is not None:
            return
        s = self._settings
        limits = httpx.Limits(
            max_connections=20,
            max_keepalive_connections=10,
            keepalive_expiry=30.0,
        )
        transport = httpx.AsyncHTTPTransport(retries=1, limits=limits)
        self._client = httpx.AsyncClient(transport=transport)
        self.eastmoney = EastmoneyAdapter(
            self._client,
            base_url=s.eastmoney_base,
            his_base_url=s.eastmoney_his_base,
            ex_base_url=s.eastmoney_ex_base,
            raw_store=self.raw_store,
            cache=self.cache,
            quote_ttl=s.quote_ttl,
            kline_ttl=s.kline_ttl,
            snapshot_ttl=s.snapshot_ttl,
            timeout=s.http_timeout,
        )
        self.tencent = TencentAdapter(
            self._client,
            raw_store=self.raw_store,
            cache=self.cache,
            timeout=s.http_timeout,
        )
        self.calendar = EastmoneyCalendarAdapter(self.eastmoney, cache=self.cache)

        self.get_quote = GetQuote(self.eastmoney)
        self.get_depth = GetDepth(self.tencent)
        self.get_kline = GetKline(self.eastmoney)
        self.get_index_kline = GetIndexKline(self.eastmoney)
        self.get_zt_pool = GetZtPool(self.eastmoney, self.calendar)
        self.get_dragon_tiger = GetDragonTiger(self.eastmoney, self.calendar)
        self.get_sector_flow = GetSectorFlow(self.eastmoney)
        self.get_ranking = GetRanking(self.eastmoney)

    async def stop(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
