"""marketdata 依赖组装：按 settings 解析数据源，一次创建 client / adapters / 用例。

- 源名 → 适配器类由 `registry.py` 负责；这里只做「解析 + 组装 + 生命周期」；
- 换源不改代码：改 `marketdata_source` / `marketdata_news_sources` /
  `marketdata_fallback_sources`（接入指南见 docs/data-source-adapter.md）；
- 东财专属的边缘钉 IP 与浏览器指纹跟着 `EastmoneyAdapter` 走，不再污染别的源。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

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
    GetSealSeries,
    GetSealSlots,
    GetSectorWater,
)
from app.marketdata.application.breadth import GetMarketBreadth
from app.marketdata.application.collect_daily_kline import CollectDailyKline
from app.marketdata.application.dynamic_analysis import (
    GetForwardReturns,
    GetSectorRotation,
    GetSectorTrendMatrix,
    GetThemeValidation,
)
from app.marketdata.application.emotion import GetEmotion
from app.marketdata.application.watch_facts import (
    GetWatchSectorFacts,
    GetWatchStockFacts,
)
from app.marketdata.application.get_auction_process import GetAuctionProcess
from app.marketdata.application.get_index_minute import GetIndexMinuteBars
from app.marketdata.application.get_indexes import ListIndexes
from app.marketdata.application.get_live_screen_quotes import GetLiveScreenQuotes
from app.marketdata.application.get_market_temperature import (
    GetMarketTemperature,
    GetSectorTemperature,
    GetStockTemperature,
)
from app.marketdata.application.get_minute import GetMinuteBars
from app.marketdata.application.get_overseas import GetOverseas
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
from app.marketdata.application.get_speed import GetSectorSpeed, GetStockSpeed
from app.marketdata.application.get_volume_ratios import GetVolumeRatios
from app.marketdata.application.lhb_history import (
    GetLhbDates,
    GetLhbProfiles,
    GetLhbSeats,
)
from app.marketdata.application.lhb_stats import is_investor_category_seat
from app.marketdata.application.lhb_view import enrich_lhb_rows
from app.marketdata.application.market_session import GetMarketSession
from app.marketdata.application.refresh_seat_stats import RefreshLhbSeatStats
from app.marketdata.application.relative_strength import (
    GetRelativeStrength,
    GetRelativeStrengthRanking,
)
from app.marketdata.application.search import GetIndexSnapshot, ResolveCode, SearchMarket
from app.marketdata.application.sector_flow_local import PollSectorFlow, ReconcileSectorFlow
from app.marketdata.application.sector_view import (
    GetSectorBoard,
    GetSectorPool,
    GetSectorProfile,
)
from app.marketdata.application.source_router import (
    RouteSelector,
    SourceRouter,
)
from app.marketdata.application.strategy_temperature import StrategyTemperatureProvider
from app.marketdata.application.trading_calendar import GetTradingCalendar
from app.marketdata.domain import index_catalog
from app.marketdata.domain.ports import AuctionSourcePort, DailySnapshotPort, NewsSourcePort
from app.marketdata.domain.source_health import (
    HealthTransition,
    InMemorySourceHealthStore,
)
from app.marketdata.infrastructure import registry
from app.marketdata.infrastructure.auction_source import EastmoneyAuctionAdapter
from app.marketdata.infrastructure.circuit import SourceCircuitBreaker
from app.marketdata.infrastructure.daily_snapshot_source import (
    EastmoneyDailySnapshotAdapter,
)
from app.marketdata.infrastructure.db_ranking import DbRankingAdapter, LockedFirstRanking
from app.marketdata.infrastructure.db_relative_strength import DbRelativeStrengthAdapter
from app.marketdata.infrastructure.db_snapshot import (
    DbKlineAdapter,
    DbQuoteAdapter,
    DbSnapshotAdapter,
    LockedFirstKline,
    LockedFirstQuote,
    LockedFirstSnapshot,
    LockedFirstZtReasons,
)
from app.marketdata.infrastructure.db_stock_sectors import DbStockSectorAdapter
from app.marketdata.infrastructure.eastmoney import EastmoneyCalendarAdapter
from app.marketdata.infrastructure.gap_recorder import SqlGapRecorder
from app.marketdata.infrastructure.index_quotes import IndexQuoteCache
from app.marketdata.infrastructure.legacy_failover import (
    LegacyAuctionProcessFailover,
    LegacyKlineFailover,
    LegacyQuoteFailover,
)
from app.marketdata.infrastructure.listing import ListingAwareQuotePort, ListingIndexResolver
from app.marketdata.infrastructure.pinned_backend import PinnedNetworkBackend
from app.marketdata.infrastructure.provenance import SourceTaggedPort
from app.marketdata.infrastructure.ratelimit import HostRateLimiter
from app.marketdata.infrastructure.routed_ports import (
    RoutedAuctionPort,
    RoutedAuctionProcessPort,
    RoutedDailySnapshotPort,
    RoutedIndexQuotePort,
    RoutedKlinePort,
    RoutedMinutePort,
    RoutedNewsSource,
    RoutedOverseasPort,
    RoutedQuotePort,
    RoutedSectorFlowPort,
    RoutedSnapshotPort,
)
from app.marketdata.infrastructure.routing_switch import (
    RoutingModeSwitch,
    SwitchablePort,
)
from app.marketdata.infrastructure.sector_flow_local import LocalSectorFlowAdapter
from app.marketdata.infrastructure.source_catalog_repo import (
    SessionSourceCatalog,
)
from app.marketdata.infrastructure.source_health import SqlSourceHealthRepository
from app.marketdata.infrastructure.dynamic_analysis_repo import DynamicAnalysisRepository
from app.marketdata.infrastructure.sync_repository import ACTIVE_SEAT_GRADES, SqlSyncRepository
from app.marketdata.infrastructure.transport import build_client
from app.shared.infra.cache import TTLCache
from app.shared.infra.db import session_scope
from app.shared.infra.raw_store import RawStore
from app.shared.kernel.data_capability import DataCapability

logger = logging.getLogger(__name__)


@asynccontextmanager
async def market_repo_scope():
    """只读用的短事务：一次请求一个 session，读完即释放。"""
    async with session_scope() as session:
        yield SqlSyncRepository(session)


@asynccontextmanager
async def dynamic_repo_scope():
    """动态分析只读短事务：板块矩阵 / 盘中轮动 / 题材验证 / 前向收益。"""
    async with session_scope() as session:
        yield DynamicAnalysisRepository(session)


async def _load_emotion(trade_date):
    async with market_repo_scope() as repo:
        return await repo.get_emotion(trade_date)


async def _load_zt_codes(trade_date):
    async with market_repo_scope() as repo:
        return await repo.list_zt_codes(trade_date)


def _source_names(raw: str) -> list[str]:
    """逗号分隔的源名，去空、去重、保序。"""
    return list(dict.fromkeys(p.strip() for p in (raw or "").split(",") if p.strip()))


def _fold_quote(ports: list[Any]) -> Any:
    """行情降级链：1 个源直接返回，多个源按顺序套 LegacyQuoteFailover。"""
    if len(ports) == 1:
        return ports[0]
    node = ports[-1]
    for port in reversed(ports[:-1]):
        node = LegacyQuoteFailover(port, node)
    return node


class MarketDataContainer:
    def __init__(
        self,
        settings: Settings,
        *,
        auction_process_interval: Callable[[], float] | None = None,
    ) -> None:
        self._settings = settings
        # 竞价过程帧的**运行时**采集间隔（后台「数据接口」页 `collection.auction_process.
        # interval_seconds`）。注册默认值在 settings 里，但管理员可热更；读侧
        # `GetAuctionProcess.expected_frames` 必须跟着同一份配置算，否则覆盖率 gap 算错。
        # 具体来源由 main 注入（采集开关在 system 域，marketdata 不反向 import）。
        self._auction_process_interval = auction_process_interval
        # 路由模式可以在后台运行时切换（legacy ⇄ routed），读路径两套实现都装配，
        # 由 SwitchablePort 逐次择一；启动默认值先取 env，main 起来后再用 config 覆盖。
        self.routing_switch = RoutingModeSwitch(
            getattr(settings, "source_routing_mode", "legacy")
        )
        self._client: httpx.AsyncClient | None = None
        self._ctx: registry.SourceContext | None = None
        self._sources: dict[tuple[str, str | None], Any] = {}
        # 源级熔断器：start() 里按 settings 建，套在共享 client 上（见 circuit.py）
        self.breaker: SourceCircuitBreaker | None = None
        # 源级限速：按 host 令牌桶，所有适配器共用同一个 client 也就共用一份配额
        self.rate_limiter: HostRateLimiter | None = None

        self.cache = TTLCache()
        self.raw_store = RawStore(
            settings.raw_store_dir, enabled=settings.raw_store_enabled
        )
        # 主源：行情/快照/排行/个股详情都走它（默认为东财）
        self.primary: Any | None = None
        # 兼容老装配点（调度/探活按属性名取适配器）；主源不是东财时为 None
        self.eastmoney: Any | None = None
        # 第 6 轮评审 P3：dragon-tiger 列表读侧缺口记录器（装配前先占位，
        # `_attach_lhb_gap_recorder` 未就绪时适配器保持仅日志）。
        self.gap_recorder: Any | None = None
        self.calendar: EastmoneyCalendarAdapter | None = None

        self.quote_port: Any | None = None
        self.kline_port: Any | None = None
        self.snapshot_port: Any | None = None
        # 五档盘口：按 `marketdata_depth_source` 从注册表选（默认腾讯，主源不提供五档）
        self.depth_port: Any | None = None
        # 批量五档是可选能力：选中的源没有 get_depths 时为 None，快照只落 tick
        self.depth_batch_port: Any | None = None
        # 3 秒行情流（M1）：腾讯单响应批量 tick+五档，与上面适配器共享同一 client
        # （同一个 HostRateLimiter/熔断器），不新增外部行情源。
        self.quote_stream_source: Any | None = None
        # 3 秒流 ring 由 main.py 创建后回填；默认关闭时为 None，微观结构用例自动回退本地库
        self.quote_stream_ring: Any | None = None
        self.get_market_temperature: GetMarketTemperature | None = None
        self.get_stock_temperature: GetStockTemperature | None = None
        self.get_sector_temperature: GetSectorTemperature | None = None
        self.strategy_temperature_provider: StrategyTemperatureProvider | None = None
        self.sina: Any | None = None
        self.sina_kline: Any | None = None
        # 资讯源按 settings 顺序装配；同题归并时第一个是主源
        self.cls_news: Any | None = None
        self.wscn_news: Any | None = None
        self.news_source: Any | None = None
        self.news_sources: list[NewsSourcePort] = []
        self._news_by_name: dict[str, Any] = {}
        self.auction_source: AuctionSourcePort | None = None
        # 当日全市场日线快照（收盘后一次 clist）；主源不是东财时为 None
        self.daily_snapshot_source: DailySnapshotPort | None = None
        self.get_quote: GetQuote | None = None
        self.get_market_session: GetMarketSession | None = None
        self.get_trading_calendar: GetTradingCalendar | None = None
        self.get_quotes: GetQuotes | None = None
        self.get_depth: GetDepth | None = None
        # 这两个用例只依赖必装端口（主源 / 仓储），装配完成前不会被路由访问，
        # 类型上不给 Optional，免得调用方每次都要断言（见 routes 的 _container 守卫）。
        self.get_speed: GetStockSpeed
        self.get_sector_speed: GetSectorSpeed
        self.get_kline: GetKline | None = None
        self.get_index_kline: GetIndexKline | None = None
        self.list_indexes: ListIndexes | None = None
        self.get_index_minute: GetIndexMinuteBars | None = None
        self.get_overseas: GetOverseas | None = None
        self.get_zt_pool: GetZtPool | None = None
        self.get_zb_pool: GetZbPool | None = None
        self.get_dt_pool: GetDtPool | None = None
        self.get_sprint_pool: GetSprintPool | None = None
        self.get_dragon_tiger: GetDragonTiger | None = None
        self.get_sector_flow: GetSectorFlow | None = None
        self.get_sector_members: GetSectorMembers | None = None
        self.get_relative_strength: GetRelativeStrength | None = None
        self.get_relative_strength_ranking: GetRelativeStrengthRanking | None = None
        self.get_sector_flow_history: GetSectorFlowHistory | None = None
        # 动态分析：板块趋势矩阵 / 盘中轮动 / 题材次日验证 / 前向收益导出
        self.get_sector_trend_matrix: GetSectorTrendMatrix | None = None
        self.get_sector_rotation: GetSectorRotation | None = None
        self.get_theme_validation: GetThemeValidation | None = None
        self.get_forward_returns: GetForwardReturns | None = None
        self.get_watch_stock_facts: GetWatchStockFacts | None = None
        self.get_watch_sector_facts: GetWatchSectorFacts | None = None
        self.get_lhb_detail: GetLhbDetail | None = None
        self.get_ranking: GetRanking | None = None
        self.get_minute: GetMinuteBars | None = None
        # 板块资金本地实时（盘中 Σ成分股 → 内存快照 / 收盘影子对拍）
        self.sector_live: LocalSectorFlowAdapter | None = None
        self.poll_sector_flow: PollSectorFlow | None = None
        # 盘中全市场箱体突破扫描（S2）：clist 全市场快照，由 analysis 用例调用
        self.get_live_screen_quotes: GetLiveScreenQuotes | None = None
        # 批量量比（watch 阈值条件用）：复用东财 ulist f10，主源不支持时不装配
        self.get_volume_ratios: GetVolumeRatios | None = None
        self.reconcile_sector_flow: ReconcileSectorFlow | None = None

        # 能力级路由（P2）：健康存储始终存在（legacy 也照常写），路由器只在
        # `SOURCE_ROUTING_MODE=routed` 时装配。
        self.routed = False
        self.health_repository: SqlSourceHealthRepository | None = None
        self.health_store: InMemorySourceHealthStore | None = None
        self.catalog: SessionSourceCatalog | None = None
        self.route_selector: RouteSelector | None = None
        self.source_router: SourceRouter | None = None
        # 源端口（同步落库专用，见 start() 注释）：legacy 是 Fallback* 链，
        # routed 是 Routed* 端口。
        self.source_quote_port: Any = None
        self.source_kline_port: Any = None
        self.source_snapshot_port: Any = None
        self.source_sector_flow_port: Any = None
        # 批量分钟/外盘：批量同步专用，读接口仍走 primary/kline_port（见 start()）。
        self.source_minute_port: Any = None
        self.source_overseas_port: Any = None

    def _attach_lhb_gap_recorder(self, adapter: Any) -> None:
        """给东财适配器注入 `(lhb, partial)` 缺口记录器（第 6 轮评审 P3）。

        读侧「未取尽」此前只在日志可见，调用方拿裸 list 无从判断；缺口行让
        管理端与「已发布」判据跨进程可见（docs/mcp-tools.md 已发布口径）。
        只对实现了 attach 的适配器生效；记录器尚未装配时跳过，之后经
        `_source()` 建出的实例自然带上。
        """
        attach = getattr(adapter, "attach_lhb_gap_recorder", None)
        if attach is not None and self.gap_recorder is not None:
            attach(self.gap_recorder)

    def _source(
        self, name: str, plugins: str, *, capability: DataCapability | None = None
    ) -> Any:
        """按 (源名, 用途) 记忆化实例化：同一个源不会重复建连接池/适配器。"""
        key = (name, capability)
        if key not in self._sources:
            obj = registry.build(
                name, self._require_ctx(), capability=capability, plugins=plugins
            )
            self._sources[key] = obj
            # 只有源级（capability=None）的东财适配器才是 `self.eastmoney`：
            # 路由按能力懒建时可能建出 EastmoneyAuctionAdapter 等，不能覆盖它。
            if name == "eastmoney" and capability is None:
                self.eastmoney = obj
            self._attach_lhb_gap_recorder(obj)
        return self._sources[key]

    def _port_for(self, name: str, capability: DataCapability) -> Any | None:
        """路由器的源端口工厂：按 (源, 能力) 懒建适配器，装配失败就当该源不可用。"""
        try:
            return self._source(
                name, self._settings.marketdata_source_plugins, capability=capability
            )
        except Exception:
            logger.warning(
                "源 %s 装配 %s 适配器失败，选路时跳过", name, capability.value, exc_info=True
            )
            return None

    @property
    def routing_mode(self) -> str:
        """当前生效的路由模式（`legacy` / `routed`）。"""
        return self.routing_switch.mode

    def set_routing_mode(self, mode: str) -> None:
        """后台切源：只改读路径的择一开关，进程不重启。"""
        self.routing_switch.set(mode)

    def source_port(self, name: str, capability: DataCapability) -> Any | None:
        """探活任务用的公开端口工厂（与路由器共用同一份适配器记忆化）。"""
        return self._port_for(name, capability)

    def _require_ctx(self) -> registry.SourceContext:
        if self._ctx is None:
            raise RuntimeError("MarketDataContainer.start() 尚未执行")
        return self._ctx

    def _build_health_routing(self) -> None:
        """装配健康存储与（routed 模式下的）路由器。"""
        s = self._settings
        self.health_repository = SqlSourceHealthRepository()
        self.health_store = InMemorySourceHealthStore(
            failure_threshold=s.source_failure_threshold,
            cooldown_seconds=s.source_cooldown_seconds,
            recover_successes=s.source_recover_successes,
            ttl_seconds=s.source_health_ttl_seconds,
            repository=self.health_repository,
        )
        self.routed = s.source_routing_mode.strip().lower() == "routed"
        # 探活任务在两种模式下都要跑（legacy 只写健康、不参与选路），所以目录端口
        # 与健康存储始终装配；只有路由器是 routed 模式专属。
        self.catalog = SessionSourceCatalog()
        # 路由器在 legacy 下也装配：后台切到 routed 时马上可用（SwitchablePort 择一）。
        enabled: set[DataCapability] = set()
        for value in _source_names(s.source_routed_capabilities):
            try:
                enabled.add(DataCapability(value))
            except ValueError:
                logger.warning("SOURCE_ROUTED_CAPABILITIES 里的 %r 不是合法能力，已忽略", value)
        self.route_selector = RouteSelector(
            self.catalog,
            self.health_store,
            self._port_for,
            min_dwell_seconds=s.source_min_dwell_seconds,
            enabled_capabilities=enabled,
        )
        self.source_router = SourceRouter(
            self.route_selector, self.health_store, on_transition=self._emit_source_event
        )

    async def _emit_source_event(self, transition: HealthTransition) -> None:
        """健康状态迁移落事件中枢（P2.5）：降级一条、恢复一条，dedupe 按天去重。

        `affected_endpoints` 故意留空：端点属于 system 领域，marketdata 不能反向 import，
        管理页要用时按 `capability` join 自己的端点表。
        """
        from app.shared.events.domain.models import NewEvent
        from app.shared.events.infrastructure.sql_store import SqlEventStore
        from app.shared.kernel.time import now_cn, to_beijing_iso

        trade_date = transition.trade_date or now_cn().date()
        capability = transition.capability.value
        payload = {
            "source": transition.source,
            "capability": capability,
            "from_status": transition.from_status,
            "to_status": transition.to_status,
            "consecutive_failures": transition.consecutive_failures,
            "last_error_kind": transition.last_error_kind,
            "last_ok_at": (
                to_beijing_iso(transition.last_ok_at)
                if transition.last_ok_at is not None
                else None
            ),
            "cooldown_until": (
                to_beijing_iso(transition.cooldown_until)
                if transition.cooldown_until is not None
                else None
            ),
        }
        # 两条分支各写一个字面量 type：事件目录测试按 AST 扫 `NewEvent(type=...)`，
        # 变量 type 会被判成「未登记的动态构造点」。
        if transition.to_status == "ok":
            event = NewEvent(
                type="system.source_recovered",
                subject_type="datasource",
                subject_id=transition.source,
                payload=payload,
                dedupe_key=f"src-recovered:{transition.source}:{capability}:{trade_date}",
                origin="scheduler",
                as_of=transition.at,
            )
        else:
            event = NewEvent(
                type="system.source_degraded",
                subject_type="datasource",
                subject_id=transition.source,
                payload=payload,
                dedupe_key=(
                    f"src-degraded:{transition.source}:{capability}:"
                    f"{transition.to_status}:{trade_date}"
                ),
                origin="scheduler",
                as_of=transition.at,
            )
        try:
            async with session_scope() as session:
                await SqlEventStore(session).append(event)
                await session.commit()
        except Exception:
            # 健康事件是观测，不是业务前置；写不进去不能把请求带崩
            logger.warning(
                "源健康事件写入失败：%s %s", event.type, event.dedupe_key, exc_info=True
            )

    async def _load_health(self) -> None:
        """启动时把健康快照与目录启用状态灌进内存（DB 不可用就按空状态启动）。"""
        if self.health_store is None or self.catalog is None:
            if self.health_store is not None and self.health_repository is not None:
                try:
                    await self.health_store.load()
                except Exception:
                    logger.warning("源健康快照载入失败，按空状态启动", exc_info=True)
            return
        try:
            await self.health_store.load()
            entries: list[tuple[str, DataCapability, bool]] = []
            for view in await self.catalog.sources():
                for cap in view.capabilities:
                    entries.append((view.name, cap.capability, view.enabled and cap.enabled))
            self.health_store.sync_catalog(entries)
        except Exception:
            logger.warning("源健康快照载入失败，按空状态启动", exc_info=True)

    async def start(self) -> None:
        if self._client is not None:
            return
        s = self._settings
        plugins = s.marketdata_source_plugins
        primary_name = s.marketdata_source.strip()
        if not primary_name:
            raise ValueError("marketdata_source 不能为空；请填注册表里的源名")
        depth_name = s.marketdata_depth_source.strip()
        if not depth_name:
            raise ValueError(
                "marketdata_depth_source 不能为空；请填注册表里的源名"
            )

        # 先解析主源类：源名写错时在建 client / 装 edge 之前就报清楚
        primary_cls = registry.adapter_class(primary_name, plugins=plugins)
        registry.adapter_class(depth_name, capability=DataCapability.DEPTH, plugins=plugins)
        # 源级熔断：所有适配器共用这一个 client，也就共用一份「哪个 host 正在冷却」的
        # 计数。东财封禁时它把重试风暴掐在传输层，适配器与 fallback 链路无需改动。
        self.breaker = SourceCircuitBreaker(
            failure_threshold=s.marketdata_circuit_failures,
            cooldown_seconds=s.marketdata_circuit_cooldown,
        )
        # 源级限速：按 host 令牌桶，事前掐住任何调用方的扇出（item 327）。与熔断
        # 共用同一个 client，组合顺序见 transport.build_client（熔断在外、限速在内）。
        self.rate_limiter = HostRateLimiter(
            rate=s.market_upstream_rate_limit,
            burst=s.market_upstream_rate_burst,
            max_wait=s.market_upstream_rate_max_wait,
        )
        self._client = build_client(
            headers=registry.default_headers(primary_cls),
            timeout=s.http_timeout,
            breaker=self.breaker,
            limiter=self.rate_limiter,
            # 钉边缘 IP 放在连接层：uvloop 会绕过 socket 补丁，见 pinned_backend.py
            network_backend=PinnedNetworkBackend() if s.em_edge_enabled else None,
        )
        self._ctx = registry.SourceContext(
            client=self._client,
            settings=s,
            raw_store=self.raw_store,
            cache=self.cache,
        )
        # 健康存储/路由器先建：后面的 auction/daily 端口在 routed 模式下要换成路由端口
        self._build_health_routing()
        await self._load_health()
        # P3.3：缺口记录与选路模式正交，两种模式都要有（调度链路失败可见性）
        self.gap_recorder = SqlGapRecorder()

        self.primary_name = primary_name
        self.primary = registry.build(primary_name, self._ctx, plugins=plugins)
        # 方法清单来自源目录的能力声明（P1 起不再有手工 PRIMARY_METHODS 清单）。
        registry.validate_adapter(primary_name, self.primary, plugins=plugins)
        # 主源还要能独立承担读路径（行情/快照/排行/个股详情/板块），能力声明之外的
        # 方法集合由目录的读路径能力派生，换主源时仍然启动即报错。
        registry.require_methods(
            self.primary, registry.primary_surface_methods(), name=primary_name
        )
        if primary_name == "eastmoney":
            self.eastmoney = self.primary
            self._attach_lhb_gap_recorder(self.primary)

        # 五档盘口：按配置从注册表选源（默认腾讯，东财不返回五档）；管理端探活
        # 与快照采集都按 depth_port / depth_batch_port 取，不再固定指向腾讯。
        self.depth_port = self._source(
            depth_name, plugins, capability=DataCapability.DEPTH
        )
        registry.validate_adapter(
            depth_name, self.depth_port, capability=DataCapability.DEPTH, plugins=plugins
        )
        # P3 provenance：五档走的不是 routed 链路，直连适配器成功即记源。
        self.depth_port = SourceTaggedPort(depth_name, self.depth_port)
        # 批量五档是可选能力：源没有实现 get_depths 时快照降级为只落 tick
        self.depth_batch_port = (
            self.depth_port
            if registry.supports(self.depth_port, "get_depths")
            else None
        )
        # 3 秒行情流复用腾讯适配器（独立实例、共享同一 client/限速/熔断）
        self.quote_stream_source = self._source("tencent", plugins)

        # 板块资金流备源 / 指数 K 线备源
        self.sina = self._source("sina", plugins)
        self.sina_kline = self._source(
            "sina", plugins, capability=DataCapability.KLINE_INDEX
        )

        # 涨停原因（同花顺涨停揭秘）：与资讯源 ths 是两个适配器，按 capability 区分
        self.ths = self._source("ths", plugins)
        registry.validate_adapter(
            "ths", self.ths, capability=DataCapability.ZT_REASON, plugins=plugins
        )

        self._news_by_name = {}
        self.news_sources = []
        for name in _source_names(s.marketdata_news_sources):
            news = self._source(name, plugins, capability=DataCapability.NEWS)
            registry.validate_adapter(
                name, news, capability=DataCapability.NEWS, plugins=plugins
            )
            self._news_by_name[name] = news
            # 资讯是 fanout 能力：并发拉所有源，不能走 SourceRouter.call（那只会取第一个
            # 健康源）。routed 模式下给每个源套一层健康代理——冷却中的源直接被跳过，
            # 成功/失败都回写健康，让真实流量也喂状态机。
            self.news_sources.append(
                RoutedNewsSource(name, news, self.health_store)
                if self.routed and self.health_store is not None
                else news
            )
        self.cls_news = self._news_by_name.get("cls")
        self.wscn_news = self._news_by_name.get("wscn")
        # 老属性名沿用：未配置 ths 资讯源时为 None
        self.news_source = self._news_by_name.get("ths")

        self.auction_source = SwitchablePort(
            "auction",
            self.routing_switch,
            SourceTaggedPort(
                "eastmoney",
                EastmoneyAuctionAdapter(self._client, timeout=s.http_timeout),
            ),
            RoutedAuctionPort(self.source_router)
            if self.source_router is not None
            else None,
        )

        # 竞价**过程**（09:15–09:25 逐帧）：新浪主源（逐帧真值、股/元）→ 腾讯备源
        # （量以手取整）。两个适配器都按能力级 adapter 声明实例化，不走 `self.sina`
        # （那个是板块/分时用默认 adapter 的实例）。
        self.sina_auction_process = self._source(
            "sina", plugins, capability=DataCapability.AUCTION_PROCESS
        )
        self.tencent_auction_process = self._source(
            "tencent", plugins, capability=DataCapability.AUCTION_PROCESS
        )
        self.auction_process_source = SwitchablePort(
            "auction_process",
            self.routing_switch,
            LegacyAuctionProcessFailover(
                self.sina_auction_process, self.tencent_auction_process
            ),
            RoutedAuctionProcessPort(self.source_router)
            if self.source_router is not None
            else None,
        )

        # 降级链：源名与主源相同就跳过；不支持该能力的源（例如新浪没有 get_quote）
        # 自动不参与，而不是启动失败。
        quote_ports: list[Any] = [self.primary]
        kline_ports: list[Any] = [self.primary]
        for name in _source_names(s.marketdata_fallback_sources):
            if name == primary_name:
                continue
            source = self._source(name, plugins)
            if registry.supports(source, "get_quote"):
                quote_ports.append(source)
            if not registry.supports(source, "get_index_kline"):
                source = self._source(
                    name, plugins, capability=DataCapability.KLINE_INDEX
                )
            if registry.supports(source, "get_index_kline"):
                kline_ports.append(source)

        # 源端口：只连上游、不读本库。**凡是「同步落库」用例都必须用它**——
        # 把下面三个读优先端口交给 Sync* 会自举：同步时先读本库旧行再写回本库，
        # 库永远学不到新的一天（2026-11-23 指数盘后停在 11-20 的根因）。
        # legacy 固定顺序降级（P3 provenance 在仓储写入口统一 resolve）。
        legacy_snapshot_port = self.primary
        legacy_quote_port = _fold_quote(quote_ports)
        legacy_kline_port = LegacyKlineFailover(*kline_ports)
        legacy_sector_flow_port = SourceTaggedPort("sina", self.sina)
        # 批量分钟/外盘在 legacy 仍是主源直连，与 P5.5 之前逐字节一致；
        # 记源代理由 `run_sync._batch_port` 统一套（同 seal 的处理）。
        legacy_minute_port = self.primary
        legacy_overseas_port = self.primary
        # routed 一侧：能力级路由，健康 + 优先级选源，主源失败自动漂移、恢复自动切回。
        routes = self.source_router
        self.source_snapshot_port = SwitchablePort(
            "snapshot",
            self.routing_switch,
            legacy_snapshot_port,
            RoutedSnapshotPort(routes) if routes is not None else None,
        )
        self.source_quote_port = SwitchablePort(
            "quote",
            self.routing_switch,
            legacy_quote_port,
            RoutedQuotePort(routes) if routes is not None else None,
        )
        self.source_kline_port = SwitchablePort(
            "kline",
            self.routing_switch,
            legacy_kline_port,
            RoutedKlinePort(routes) if routes is not None else None,
        )
        self.source_sector_flow_port = SwitchablePort(
            "sector_flow",
            self.routing_switch,
            legacy_sector_flow_port,
            RoutedSectorFlowPort(routes) if routes is not None else None,
        )
        self.source_minute_port = SwitchablePort(
            "minute",
            self.routing_switch,
            legacy_minute_port,
            RoutedMinutePort(routes) if routes is not None else None,
        )
        self.source_overseas_port = SwitchablePort(
            "overseas",
            self.routing_switch,
            legacy_overseas_port,
            RoutedOverseasPort(routes) if routes is not None else None,
        )

        # 日历从沪深 300 指数日线倒推交易日：必须接 `source_kline_port` 而不是裸
        # `self.primary`。东财指数日线被封时，routed 模式会切 KLINE_INDEX 的备源、
        # legacy 模式按 `marketdata_fallback_sources` 顺序降级；挂 primary 则整链失败，
        # 把「日历不可用」放大成当日快照与多个依赖日历的任务一起退化。
        # `EastmoneyCalendarAdapter` 是历史命名，构造参数就是 `KlinePort`（改名另议）。
        self.calendar = EastmoneyCalendarAdapter(
            self.source_kline_port, cache=self.cache
        )

        # 盘后读库：池子/龙虎榜/板块在数据定格后直接读 PG，减少上游调用；K 线同理。
        # 只给「读接口」用，不要交给 Sync*（见上）。
        self.db_snapshot = DbSnapshotAdapter(session_scope)
        self.snapshot_port = LockedFirstSnapshot(self.db_snapshot, self.source_snapshot_port)
        # 上市初期无涨跌幅（item 190）：上市日三级兜底（securities → kline 首日 → 东财 F10），
        # 拿不到就当「有涨跌幅」。包在 quote_port 这一层，agent 工具 / 监控评估 /
        # 交易适配器一次覆盖；拿不到上市日时重算结果与原来一致，普通股票行为不变。
        self.listing = ListingIndexResolver(
            market_repo_scope,
            self.calendar,
            source=getattr(self, "eastmoney", None),
        )
        self.quote_port = ListingAwareQuotePort(
            LockedFirstQuote(DbQuoteAdapter(session_scope), self.source_quote_port),
            self.listing,
        )
        self.kline_port = LockedFirstKline(
            DbKlineAdapter(session_scope),
            self.source_kline_port,
        )
        self.get_quote = GetQuote(self.quote_port)
        # 顶栏/agent 时间语境：纯函数（market_phase + 休市表），不依赖任何 adapter
        self.get_market_session = GetMarketSession()
        # 交易日历（agent 查某日/区间）：与 /session、用户端 /calendar 同一份休市表
        self.get_trading_calendar = GetTradingCalendar()
        self.get_quotes = GetQuotes(self.quote_port)
        self.get_depth = GetDepth(self.depth_port)
        self.get_kline = GetKline(self.kline_port, history_port=DbKlineAdapter(session_scope))
        # 指数日线：国内读 index_kline / 外盘读 overseas_kline，按目录里的 series 分派。
        self.get_index_kline = GetIndexKline(self.kline_port, market_repo_scope, history_port=DbKlineAdapter(session_scope))
        self.get_zt_reasons = GetZtReasons(
            LockedFirstZtReasons(self.db_snapshot, self.ths), self.calendar
        )
        self.get_zt_pool = GetZtPool(self.snapshot_port, self.calendar)
        self.get_limit_up_ladder = GetLimitUpLadder(
            self.get_zt_pool, reasons=self.get_zt_reasons
        )
        self.get_zb_pool = GetZbPool(self.snapshot_port, self.calendar)
        self.get_dt_pool = GetDtPool(self.snapshot_port, self.calendar)
        self.get_sprint_pool = GetSprintPool(self.snapshot_port)
        self.get_dragon_tiger = GetDragonTiger(self.snapshot_port, self.calendar)
        # 注意传的是 market_repo_scope（产出 SqlSyncRepository），不是裸 session_scope：
        # 盘中读、收盘对拍写都走同一个仓储，对拍只写 sector_flow_recon 一张汇总表。
        self.sector_live = LocalSectorFlowAdapter(
            market_repo_scope,
            self.eastmoney,
            # 两拍（2 分钟一拍 → 4 分钟）算「还在更新」，退一步也留 4 分钟下限。
            max_age_seconds=max(s.sector_live_interval_seconds * 2, 240.0),
        )
        self.poll_sector_flow = PollSectorFlow(
            self.sector_live, interval_seconds=s.sector_live_interval_seconds
        )
        self.reconcile_sector_flow = ReconcileSectorFlow(self.sector_live)
        # 只有东财实现 clist 全市场快照；换主源时不装配（调度侧不注册该 job）
        if hasattr(self.primary, "get_live_screen_quotes"):
            self.get_live_screen_quotes = GetLiveScreenQuotes(self.primary)
        if hasattr(self.primary, "get_volume_ratios"):
            self.get_volume_ratios = GetVolumeRatios(self.primary)
        # 全市场涨跌家数：复用 sector_live 的全市场逐只快照 + 三池只数（60s 进程内缓存）
        self.get_market_breadth = GetMarketBreadth(
            self.sector_live,
            self.get_zt_pool,
            self.get_zb_pool,
            self.get_dt_pool,
        )
        self.get_sector_flow = GetSectorFlow(
            self.snapshot_port, fallback=self.source_sector_flow_port, local=self.sector_live
        )
        # 成分关系读 sector_member、行情读 kline_daily：一次查询取全板块，不打上游
        self.get_sector_members = GetSectorMembers(market_repo_scope)
        # 板块资金流历史是逐日终值：只读库（15:40 采集），库空报缺口，不再现场打 daykline
        self.get_sector_flow_history = GetSectorFlowHistory(self.db_snapshot)
        self.get_lhb_detail = GetLhbDetail(
            self.snapshot_port, self.calendar, decorator=self._decorate_lhb
        )
        self.get_lhb_dates = GetLhbDates(market_repo_scope)
        self.get_lhb_seats = GetLhbSeats(market_repo_scope)
        self.get_lhb_profiles = GetLhbProfiles(market_repo_scope)
        # 席位画像每日刷新：LHB 窗口结束后跑，写 lhb_seat_stats + 别名画像标签
        self.refresh_lhb_seat_stats = RefreshLhbSeatStats(market_repo_scope)
        # 排行：盘后 15:30 读库（kline_daily 截面 + securities.float_shares），盘中走 primary。
        # 库空仍允许回源（首次部署还没采当日日线时，宁可慢一次也别给空列表）。
        self.get_ranking = GetRanking(
            LockedFirstRanking(DbRankingAdapter(session_scope), self.primary)
        )
        self.get_emotion = GetEmotion(
            zt_pool=self.get_zt_pool,
            zb_pool=self.get_zb_pool,
            dt_pool=self.get_dt_pool,
            quotes=self.quote_port,
            load_emotion=_load_emotion,
            load_zt_codes=_load_zt_codes,
            calendar=self.calendar,
        )
        # 同步专用的池子/情绪：三池与报价都走源端口，口径不受本库旧行影响
        # （读接口用上面的 get_*_pool / get_emotion，同步落库用这一组）。
        self.source_zt_pool = GetZtPool(self.source_snapshot_port, self.calendar)
        self.source_zb_pool = GetZbPool(self.source_snapshot_port, self.calendar)
        self.source_dt_pool = GetDtPool(self.source_snapshot_port, self.calendar)
        self.source_sprint_pool = GetSprintPool(self.source_snapshot_port)
        self.source_emotion = GetEmotion(
            zt_pool=self.source_zt_pool,
            zb_pool=self.source_zb_pool,
            dt_pool=self.source_dt_pool,
            quotes=self.source_quote_port,
            load_emotion=_load_emotion,
            load_zt_codes=_load_zt_codes,
            calendar=self.calendar,
        )
        self.get_board_history = GetBoardHistory(market_repo_scope)
        self.get_sector_trend_matrix = GetSectorTrendMatrix(dynamic_repo_scope)
        self.get_sector_rotation = GetSectorRotation(dynamic_repo_scope)
        self.get_theme_validation = GetThemeValidation(dynamic_repo_scope)
        self.get_forward_returns = GetForwardReturns(dynamic_repo_scope)
        self.get_watch_stock_facts = GetWatchStockFacts(dynamic_repo_scope)
        self.get_watch_sector_facts = GetWatchSectorFacts(dynamic_repo_scope)
        self.get_limit_up_dates = GetLimitUpDates(market_repo_scope)
        self.get_seal_day = GetSealDay(market_repo_scope)
        self.get_seal_series = GetSealSeries(market_repo_scope)
        self.get_seal_slots = GetSealSlots(market_repo_scope)
        self.get_sector_water = GetSectorWater(
            market_repo_scope,
            live_max_age_seconds=max(s.sector_live_interval_seconds * 2, 240.0),
        )
        self.get_sector_board = GetSectorBoard(
            market_repo_scope,
            live_max_age_seconds=max(s.sector_live_interval_seconds * 2, 240.0),
        )
        self.get_sector_pool = GetSectorPool(market_repo_scope)
        self.get_sector_profile = GetSectorProfile(market_repo_scope)
        self.get_news = GetNews(market_repo_scope)
        self.get_news_stats = GetNewsStats(market_repo_scope)
        self.get_auction = GetAuction(market_repo_scope)
        self.get_auction_board = GetAuctionBoard(market_repo_scope, self.listing)
        # 竞价过程帧：间隔与采集侧同一个配置，expected_frames 才能和采集频率对齐。
        self.get_auction_process = GetAuctionProcess(
            market_repo_scope,
            interval_seconds=s.auction_process_interval_seconds,
            interval_provider=self._auction_process_interval,
        )
        self.search_market = SearchMarket(market_repo_scope, self.quote_port)
        self.resolve_code = ResolveCode(market_repo_scope, self.quote_port)
        # 指数实时报价：顶栏（6 个）与行情页（14 个）共用一份 10s 进程级缓存，
        # 任何一次刷新都按整张指数目录补齐 → 上游次数只跟时间有关，跟调用方数量无关。
        # routed 走 INDEX_QUOTE 能力路由（东财失败切腾讯）；legacy 保持东财直连，
        # 与 P3.4 之前的行为逐字节一致。缓存只由 IndexQuoteCache 这一层拥有。
        self.index_quote_port: Any | None = SwitchablePort(
            "index_quote",
            self.routing_switch,
            self.eastmoney,
            RoutedIndexQuotePort(self.source_router)
            if self.source_router is not None
            else None,
        )
        self.index_quotes = (
            IndexQuoteCache(
                self.index_quote_port.fetch_index_quotes,
                prefetch=[defn.secid for defn in index_catalog.all_indexes()],
            )
            if self.index_quote_port is not None
            else None
        )
        self.get_index_snapshot = GetIndexSnapshot(
            market_repo_scope,
            live=self.index_quotes.get if self.index_quotes is not None else None,
        )
        # 全量指数分区列表：一次窗口查询取每个 key 最新两根（国内 + 外盘），
        # 盘中缺口叠加东财实时报价（同上，10s 缓存一次批量 ulist）。
        self.list_indexes = ListIndexes(
            market_repo_scope,
            self.calendar,
            self.index_quotes.get if self.index_quotes is not None else None,
        )
        # 相对强度：盘后读日线截面；盘中连续竞价且实时源新鲜时，close_T 换实时价、
        # 指数基准换实时点位（盘后/不可用原样回退日线，见 docs/relative-strength.md）。
        # 个股实时源固定东财 clist 全市场批量：换主源时宁可保持日线口径，也不逐只打上游。
        relative_strength_port = DbRelativeStrengthAdapter(
            session_scope,
            live_quotes=getattr(self.eastmoney, "get_live_screen_quotes", None),
            live_index_quotes=(self.index_quotes.get if self.index_quotes is not None else None),
        )
        self.get_relative_strength = GetRelativeStrength(relative_strength_port)
        self.get_relative_strength_ranking = GetRelativeStrengthRanking(relative_strength_port)
        # 盘中市场温度/情绪/微观结构特征快照（item 633）：只读聚合既有行情/情绪/封单/板块
        # 用例；ring 由 main.py 在创建 quote_stream 后回填到 self.quote_stream_ring，未启用时
        # 个股微观结构自动回退本地 quote_tick/quote_book。
        self.get_market_temperature = GetMarketTemperature(
            emotion=self.get_emotion,
            zt_pool=self.get_zt_pool,
            seal_day=self.get_seal_day,
            sector_board=self.get_sector_board,
            repo_scope=market_repo_scope,
            calendar=self.calendar,
        )
        self.get_stock_temperature = GetStockTemperature(
            repo_scope=market_repo_scope,
            ring=lambda: self.quote_stream_ring,
            relative_strength=self.get_relative_strength,
        )
        self.get_sector_temperature = GetSectorTemperature(
            repo_scope=market_repo_scope,
            emotion=self.get_emotion,
            sector_board=self.get_sector_board,
        )
        # 策略影子观察用：把 633 三个只读快照折成 compute_features 的 temperature 映射
        # （item 640 §6.2；缺数据给 None + gap，不补 0）。market/sector 查询重 DB 做短 TTL 缓存。
        self.strategy_temperature_provider = StrategyTemperatureProvider(
            market=self.get_market_temperature,
            stock=self.get_stock_temperature,
            sector=self.get_sector_temperature,
            repo_scope=market_repo_scope,
        )
        # 指数分时：只读上游、不落库；外盘走同一入口返回 gap。
        self.get_index_minute = GetIndexMinuteBars(
            self.primary, self.kline_port, market_repo_scope, self.calendar
        )
        # 外盘日线：只读 overseas_kline（16:20 同步），请求路径不打上游
        self.get_overseas = GetOverseas(market_repo_scope)
        self.get_stock_profile = GetStockProfile(
            self.quote_port,
            self.primary,
            self.get_zt_pool,
            self.get_lhb_detail,
            self.get_zt_reasons,
            # 概念归属只读本地库（sector_member join sector_meta），不打上游
            DbStockSectorAdapter(session_scope),
        )
        # 分时图：当日走实时（klt=1），历史读 kline_minute（klt=5）
        self.get_minute = GetMinuteBars(
            self.primary, self.kline_port, market_repo_scope, self.calendar
        )
        # 涨速实时算、不落库：个股读 1 分钟线，板块读 sector_flow_tick 最近两拍
        self.get_speed = GetStockSpeed(self.primary)
        self.get_sector_speed = GetSectorSpeed(market_repo_scope)
        # 个股日线回补：只补缺不覆盖，bootstrap / 每日定时 / 数据健康修复共用。
        # 当日截面走东财批量 clist（60 个请求 vs 逐只 5900 个），所以只在主源是
        # 东财时启用——混源会把东财价写进别家口径的 kline_daily。
        legacy_daily_kline_port = (
            SourceTaggedPort(primary_name, self.primary)
            if registry.supports(self.primary, "get_daily_kline")
            else None
        )
        self.daily_kline_port = SwitchablePort(
            "daily_kline",
            self.routing_switch,
            legacy_daily_kline_port,
            RoutedKlinePort(self.source_router)
            if self.source_router is not None
            else None,
        )
        legacy_daily_snapshot_source = (
            SourceTaggedPort(
                "eastmoney",
                EastmoneyDailySnapshotAdapter(self._client, timeout=s.http_timeout),
            )
            if s.marketdata_source.strip() == "eastmoney"
            else None
        )
        self.daily_snapshot_source = SwitchablePort(
            "daily_snapshot",
            self.routing_switch,
            legacy_daily_snapshot_source,
            RoutedDailySnapshotPort(self.source_router)
            if self.source_router is not None
            else None,
        )
        self.collect_daily_kline = CollectDailyKline(
            self.daily_kline_port,
            market_repo_scope,
            snapshot=self.daily_snapshot_source,
            calendar=self.calendar,
        )

    async def _decorate_lhb(self, rows: list[dict]) -> list[dict]:
        """补龙虎榜派生列：机构/北向/活跃/普通净额 + 席位 alias/grade/tags。"""
        # 投资者分类行不参与任何派生列（P14 复审 P3-4）：取码时就按同一判据剔除，
        # 不给必然被剔的 seat_code 白查别名/画像（输出与过滤前完全一致）。
        codes = {
            seat.get("seat_code")
            for row in rows
            for seat in (row.get("seats_buy") or []) + (row.get("seats_sell") or [])
            if seat.get("seat_code")
            and not is_investor_category_seat(seat.get("seat_code"), seat.get("name"))
        }
        async with market_repo_scope() as repo:
            aliases = await repo.seat_alias_map(sorted(codes))
            # 一次按席位批量取最新画像（分块 IN），活跃席位也从这份结果推导，
            # 不再单独查一次统计表（item 350 / 方案 S4）。
            profiles = await repo.seat_grade_tags(sorted(codes))
        active = {
            code for code, profile in profiles.items()
            if profile.get("grade") in ACTIVE_SEAT_GRADES
        }
        return enrich_lhb_rows(rows, aliases=aliases, active=active, profiles=profiles)

    async def stop(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
