"""marketdata 依赖组装：一次创建 client / adapters / 用例。

- client 与 raw_store 由容器持有，lifespan 里 start / stop；
- 用例只依赖 Port，换数据源只改这里。
"""
from __future__ import annotations

from contextlib import asynccontextmanager

import httpx

from app.core.config import Settings
from app.marketdata.application.board_history import (
    GetAuction,
    GetAuctionBoard,
    GetBoardHistory,
    GetLimitUpDates,
    GetNews,
    GetNewsStats,
    GetSealDay,
    GetSectorWater,
)
from app.marketdata.application.emotion import GetEmotion
from app.marketdata.application.get_profile import GetStockProfile
from app.marketdata.application.get_quote import (
    GetDepth,
    GetIndexKline,
    GetKline,
    GetQuote,
    GetQuotes,
)
from app.marketdata.application.get_ranking import GetRanking
from app.marketdata.application.get_snapshot import (
    GetDragonTiger,
    GetDtPool,
    GetLhbDetail,
    GetLimitUpLadder,
    GetSectorFlow,
    GetSectorFlowHistory,
    GetSectorMembers,
    GetSprintPool,
    GetZbPool,
    GetZtPool,
    GetZtReasons,
)
from app.marketdata.application.lhb_history import (
    GetLhbDates,
    GetLhbProfiles,
    GetLhbSeats,
)
from app.marketdata.application.lhb_view import enrich_lhb_rows
from app.marketdata.application.search import GetIndexSnapshot, SearchMarket
from app.marketdata.application.sector_view import (
    GetSectorBoard,
    GetSectorPool,
    GetSectorProfile,
)
from app.marketdata.domain.ports import NewsSourcePort
from app.marketdata.infrastructure.auction_source import EastmoneyAuctionAdapter
from app.marketdata.infrastructure.db_snapshot import (
    DbKlineAdapter,
    DbQuoteAdapter,
    DbSnapshotAdapter,
    LockedFirstKline,
    LockedFirstQuote,
    LockedFirstSnapshot,
)
from app.marketdata.infrastructure.eastmoney import EastmoneyAdapter, EastmoneyCalendarAdapter
from app.marketdata.infrastructure.fallback import FallbackKlinePort, FallbackQuotePort
from app.marketdata.infrastructure.news_source import (
    ClsNewsAdapter,
    ThsNewsAdapter,
    WscnNewsAdapter,
)
from app.marketdata.infrastructure.sina import SinaKlineAdapter, SinaSectorAdapter
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.marketdata.infrastructure.tencent import TencentAdapter
from app.marketdata.infrastructure.ths import ThsZtReasonAdapter
from app.shared.infra.cache import TTLCache
from app.shared.infra.db import session_scope
from app.shared.infra.raw_store import RawStore
from app.shared.net import edge


@asynccontextmanager
async def market_repo_scope():
    """只读用的短事务：一次请求一个 session，读完即释放。"""
    async with session_scope() as session:
        yield SqlSyncRepository(session)


async def _load_emotion(trade_date):
    async with market_repo_scope() as repo:
        return await repo.get_emotion(trade_date)


async def _load_zt_codes(trade_date):
    async with market_repo_scope() as repo:
        return await repo.list_zt_codes(trade_date)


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

        self.quote_port: FallbackQuotePort | None = None
        self.kline_port: FallbackKlinePort | None = None
        self.sina: SinaSectorAdapter | None = None
        self.sina_kline: SinaKlineAdapter | None = None
        # 三源资讯：财联社（A 股最快、带题材）/ 华尔街见闻（海外宏观）/ 同花顺（国内公司新闻）
        self.cls_news: ClsNewsAdapter | None = None
        self.wscn_news: WscnNewsAdapter | None = None
        self.news_source: ThsNewsAdapter | None = None
        # 采集用例按顺序并发拉这些源；顺序只影响日志与 gap 顺序，不影响落库
        self.news_sources: list[NewsSourcePort] = []
        self.auction_source: EastmoneyAuctionAdapter | None = None
        self.get_quote: GetQuote | None = None
        self.get_quotes: GetQuotes | None = None
        self.get_depth: GetDepth | None = None
        self.get_kline: GetKline | None = None
        self.get_index_kline: GetIndexKline | None = None
        self.get_zt_pool: GetZtPool | None = None
        self.get_zb_pool: GetZbPool | None = None
        self.get_dt_pool: GetDtPool | None = None
        self.get_sprint_pool: GetSprintPool | None = None
        self.get_dragon_tiger: GetDragonTiger | None = None
        self.get_sector_flow: GetSectorFlow | None = None
        self.get_sector_members: GetSectorMembers | None = None
        self.get_sector_flow_history: GetSectorFlowHistory | None = None
        self.get_lhb_detail: GetLhbDetail | None = None
        self.get_ranking: GetRanking | None = None

    async def start(self) -> None:
        if self._client is not None:
            return
        # 东财边缘钉 IP：脚本/服务都从同一条路装，避免 sync CLI 走正常 DNS 被断连
        edge.configure(
            enabled=self._settings.em_edge_enabled,
            pins=self._settings.em_edge_pins,
            probe_ttl=self._settings.em_edge_probe_ttl,
        )
        edge.install()
        s = self._settings
        limits = httpx.Limits(
            max_connections=20,
            max_keepalive_connections=10,
            keepalive_expiry=30.0,
        )
        transport = httpx.AsyncHTTPTransport(retries=1, limits=limits)
        self._client = httpx.AsyncClient(
            transport=transport,
            headers={
                # 东财对裸 python 客户端会直接断连（龙头战法实测），带上浏览器指纹更稳
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
                ),
                "Referer": "https://quote.eastmoney.com/",
                "Accept": "*/*",
            },
        )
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

        self.sina = SinaSectorAdapter(
            self._client, raw_store=self.raw_store, cache=self.cache, timeout=s.http_timeout
        )
        self.sina_kline = SinaKlineAdapter(self._client, timeout=s.http_timeout)
        cls_news = ClsNewsAdapter(self._client, timeout=s.http_timeout)
        wscn_news = WscnNewsAdapter(self._client, timeout=s.http_timeout)
        ths_news = ThsNewsAdapter(self._client, timeout=s.http_timeout)
        self.cls_news = cls_news
        self.wscn_news = wscn_news
        self.news_source = ths_news
        # 财联社在前：同题归并时 cls 是主源（见 GetNews.merge_same_title）
        self.news_sources = [cls_news, wscn_news, ths_news]
        self.auction_source = EastmoneyAuctionAdapter(self._client, timeout=s.http_timeout)
        self.ths = ThsZtReasonAdapter(self._client, timeout=s.http_timeout)
        self.quote_port = FallbackQuotePort(self.eastmoney, self.tencent)
        # 盘后读库：池子/龙虎榜/板块在数据定格后直接读 PG，减少上游调用；K 线同理
        self.db_snapshot = DbSnapshotAdapter(session_scope)
        self.snapshot_port = LockedFirstSnapshot(self.db_snapshot, self.eastmoney)
        self.quote_port = LockedFirstQuote(DbQuoteAdapter(session_scope), self.quote_port)
        self.kline_port = LockedFirstKline(
            DbKlineAdapter(session_scope),
            FallbackKlinePort(self.eastmoney, self.tencent, self.sina_kline),
        )
        self.get_quote = GetQuote(self.quote_port)
        self.get_quotes = GetQuotes(self.quote_port)
        self.get_depth = GetDepth(self.tencent)
        self.get_kline = GetKline(self.kline_port)
        self.get_index_kline = GetIndexKline(self.kline_port)
        self.get_zt_reasons = GetZtReasons(self.ths, self.calendar)
        self.get_zt_pool = GetZtPool(self.snapshot_port, self.calendar)
        self.get_limit_up_ladder = GetLimitUpLadder(
            self.get_zt_pool, reasons=self.get_zt_reasons
        )
        self.get_zb_pool = GetZbPool(self.snapshot_port, self.calendar)
        self.get_dt_pool = GetDtPool(self.snapshot_port, self.calendar)
        self.get_sprint_pool = GetSprintPool(self.eastmoney)
        self.get_dragon_tiger = GetDragonTiger(self.snapshot_port, self.calendar)
        self.get_sector_flow = GetSectorFlow(self.snapshot_port, fallback=self.sina)
        self.get_sector_members = GetSectorMembers(self.eastmoney)
        self.get_sector_flow_history = GetSectorFlowHistory(self.eastmoney)
        self.get_lhb_detail = GetLhbDetail(
            self.snapshot_port, self.calendar, decorator=self._decorate_lhb
        )
        self.get_lhb_dates = GetLhbDates(market_repo_scope)
        self.get_lhb_seats = GetLhbSeats(market_repo_scope)
        self.get_lhb_profiles = GetLhbProfiles(market_repo_scope)
        self.get_ranking = GetRanking(self.eastmoney)
        self.get_emotion = GetEmotion(
            zt_pool=self.get_zt_pool,
            zb_pool=self.get_zb_pool,
            dt_pool=self.get_dt_pool,
            quotes=self.quote_port,
            load_emotion=_load_emotion,
            load_zt_codes=_load_zt_codes,
            calendar=self.calendar,
        )
        self.get_board_history = GetBoardHistory(market_repo_scope)
        self.get_limit_up_dates = GetLimitUpDates(market_repo_scope)
        self.get_seal_day = GetSealDay(market_repo_scope)
        self.get_sector_water = GetSectorWater(market_repo_scope)
        self.get_sector_board = GetSectorBoard(market_repo_scope)
        self.get_sector_pool = GetSectorPool(market_repo_scope)
        self.get_sector_profile = GetSectorProfile(market_repo_scope)
        self.get_news = GetNews(market_repo_scope)
        self.get_news_stats = GetNewsStats(market_repo_scope)
        self.get_auction = GetAuction(market_repo_scope)
        self.get_auction_board = GetAuctionBoard(market_repo_scope)
        self.search_market = SearchMarket(market_repo_scope, self.quote_port)
        self.get_index_snapshot = GetIndexSnapshot(self.kline_port, market_repo_scope)
        self.get_stock_profile = GetStockProfile(
            self.quote_port,
            self.eastmoney,
            self.get_zt_pool,
            self.get_lhb_detail,
            self.get_zt_reasons,
        )

    async def _decorate_lhb(self, rows: list[dict]) -> list[dict]:
        """补龙虎榜派生列：机构/北向/活跃/普通净额 + 买一卖一别名。"""
        codes = {
            seat.get("seat_code")
            for row in rows
            for seat in (row.get("seats_buy") or []) + (row.get("seats_sell") or [])
            if seat.get("seat_code")
        }
        async with market_repo_scope() as repo:
            aliases = await repo.seat_alias_map(sorted(codes))
            active = await repo.active_seat_codes()
        return enrich_lhb_rows(rows, aliases=aliases, active=active)

    async def stop(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
