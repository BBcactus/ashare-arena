"""数据源注册表 / 模板 / 默认装配的契约测试（不联网）。

守三条线：
- 注册表里的每个内置 spec 都能解析成类；未知源报错要列出可用源；
- `ENDPOINTS` 的 source 与 degradation_options 都是注册表里真实存在的源；
- 默认配置装配出来的适配器类型与改造前一致（换源没改行为）。
"""
from __future__ import annotations

import inspect
from datetime import date, datetime

import pytest

from app.core.config import Settings
from app.marketdata.domain.source_catalog import BUILTIN_SOURCES, SourceCapabilitySpec
from app.marketdata.infrastructure import registry
from app.marketdata.infrastructure.container import MarketDataContainer
from app.marketdata.infrastructure.db_snapshot import LockedFirstKline, LockedFirstQuote
from app.marketdata.infrastructure.eastmoney import EastmoneyAdapter
from app.marketdata.infrastructure.legacy_failover import (
    LegacyKlineFailover,
    LegacyQuoteFailover,
)
from app.marketdata.infrastructure.listing import ListingAwareQuotePort
from app.marketdata.infrastructure.news_source import (
    ClsNewsAdapter,
    ThsNewsAdapter,
    WscnNewsAdapter,
)
from app.marketdata.infrastructure.routed_ports import (
    RoutedAuctionPort,
    RoutedDailySnapshotPort,
    RoutedKlinePort,
    RoutedNewsSource,
    RoutedQuotePort,
    RoutedSectorFlowPort,
    RoutedSnapshotPort,
)
from app.marketdata.infrastructure.routing_switch import SwitchablePort
from app.marketdata.infrastructure.sina import SinaKlineAdapter
from app.marketdata.infrastructure.template import PROTOCOLS, TemplateAdapter
from app.marketdata.infrastructure.tencent import TencentAdapter
from app.system.domain.datasource import ENDPOINTS


def _protocol_methods(proto: type) -> list[str]:
    """Protocol 里声明的公开方法（方法体是 `...`，不看实现）。"""
    return sorted(
        name
        for name, value in vars(proto).items()
        if not name.startswith("_") and inspect.isfunction(value)
    )


@pytest.mark.parametrize(
    "source", BUILTIN_SOURCES, ids=lambda spec: spec.name
)
def test_resolve_builtin_source(source) -> None:
    cls = registry.resolve(source.adapter)
    assert isinstance(cls, type), f"{source.name} 的 spec 没解析成类：{source.adapter}"


@pytest.mark.parametrize(
    "source", BUILTIN_SOURCES, ids=lambda spec: spec.name
)
def test_resolve_capability_source(source) -> None:
    """每个能力的 adapter（含能力级覆盖）都能解析成类。"""
    capabilities: list[SourceCapabilitySpec] = list(source.capabilities)
    assert capabilities, f"{source.name} 没有任何能力声明"
    for declared in capabilities:
        spec = declared.adapter or source.adapter
        assert isinstance(registry.resolve(spec), type), (source.name, declared.capability)


def test_unknown_source_lists_available_sources() -> None:
    with pytest.raises(ValueError) as excinfo:
        registry.adapter_class("no_such_source")
    message = str(excinfo.value)
    assert "未知数据源" in message
    assert "eastmoney" in message
    assert "sina" in message


def test_plugin_can_override_or_add_source() -> None:
    spec = "app.marketdata.infrastructure.template:TemplateAdapter"
    plugins = f"mysource={spec}"
    assert registry.adapter_class("mysource", plugins=plugins) is TemplateAdapter
    # 插件覆盖同名内置源时以插件为准
    assert (
        registry.adapter_class("eastmoney", plugins=f"eastmoney={spec}")
        is TemplateAdapter
    )


def test_bad_plugin_entry_reports_the_entry() -> None:
    with pytest.raises(ValueError, match="name=module:Class"):
        registry.available_sources("broken-without-equals")


def test_every_endpoint_source_is_registered() -> None:
    available = set(registry.available_sources())
    missing = sorted({spec.source for spec in ENDPOINTS} - available)
    assert not missing, f"ENDPOINTS 用了未登记的源：{missing}"


def test_endpoint_capabilities_have_registered_sources() -> None:
    """端点能力都由目录里的源声明，降级选项不再静态写在端点上。"""
    available = set(registry.available_sources())
    for spec in ENDPOINTS:
        capabilities = (
            (() if spec.capability is None else (spec.capability,))
            + spec.extra_capabilities
        )
        for capability in capabilities:
            sources = registry.sources_for(capability)
            assert sources, f"{spec.id} 的 {capability.value} 没有任何源"
            assert set(sources) <= available


def test_template_covers_every_port_method() -> None:
    template = TemplateAdapter()
    missing: dict[str, list[str]] = {}
    for proto in PROTOCOLS:
        absent = [
            method
            for method in _protocol_methods(proto)
            if not callable(getattr(template, method, None))
        ]
        if absent:
            missing[proto.__name__] = absent
    assert not missing, f"template.py 缺少 Port 方法：{missing}"


def test_template_satisfies_runtime_protocols() -> None:
    template = TemplateAdapter()
    for proto in PROTOCOLS:
        assert isinstance(template, proto), f"TemplateAdapter 不是 {proto.__name__}"


def test_sync_repository_declares_replace_lhb_derived_and_template_stubs_it() -> None:
    """`SyncLhb` 调用的 `replace_lhb_derived` 必须在 Protocol 里声明、模板里有 stub。

    P9 复审登记的缺口：`SyncRepository` 只声明了 `replace_lhb`，实现类多出的方法
    让 `isinstance` 契约失真（`test_template_satisfies_runtime_protocols` 覆盖不到）。
    这里锁三件事：Protocol 的方法面包含它、`TemplateAdapter` 通过 runtime_checkable
    的 `isinstance`、stub 以 `NotImplementedError` 占位而不是静默返回空。**签名**
    一致性由下一条用例锁（`isinstance` 只查方法名存在，不查参数）。
    """
    import asyncio

    from app.marketdata.domain.ports import SyncRepository

    assert "replace_lhb_derived" in _protocol_methods(SyncRepository)
    template = TemplateAdapter()
    assert isinstance(template, SyncRepository)  # runtime_checkable：方法齐备才算
    with pytest.raises(NotImplementedError, match="replace_lhb_derived"):
        asyncio.run(
            template.replace_lhb_derived(
                date(2026, 11, 25),
                stock_stats=[],
                market_stat=None,
                orgs=[],
                ingested_at=datetime(2026, 11, 25, 17, 0),
            )
        )


def test_sync_repository_replace_lhb_derived_signatures_stay_in_sync() -> None:
    """Protocol / 实现 / stub 的 `replace_lhb_derived` 签名必须一致。

    runtime_checkable 的 `isinstance` 只查方法名存在，不查参数名、参数种类与默认值；
    任一方的关键字参数改名/改序/去掉 KEYWORD_ONLY 都在这里红。比较 `self` 之后的
    参数名序列、`inspect.Parameter.kind` 与默认值（三方都无默认值）。
    """
    from app.marketdata.domain.ports import SyncRepository
    from app.marketdata.infrastructure.sync_repository import SqlSyncRepository

    def shape(method) -> list[tuple[str, object, object]]:
        return [
            (param.name, param.kind, param.default)
            for param in inspect.signature(method).parameters.values()
            if param.name != "self"
        ]

    protocol = shape(SyncRepository.replace_lhb_derived)
    implementation = shape(SqlSyncRepository.replace_lhb_derived)
    stub = shape(TemplateAdapter.replace_lhb_derived)
    assert protocol == implementation == stub
    assert [name for name, _, _ in protocol] == [
        "trade_date",
        "stock_stats",
        "market_stat",
        "orgs",
        "ingested_at",
    ]
    assert {
        name
        for name, kind, _ in protocol
        if kind is inspect.Parameter.KEYWORD_ONLY
    } == {"stock_stats", "market_stat", "orgs", "ingested_at"}
    assert all(default is inspect.Parameter.empty for _, _, default in protocol)


@pytest.mark.asyncio
async def test_template_methods_raise_not_implemented() -> None:
    """没实现的方法必须抛 NotImplementedError，不能返回 None 冒充空数据。"""
    template = TemplateAdapter()
    with pytest.raises(NotImplementedError):
        await template.get_quote("600000")
    with pytest.raises(NotImplementedError):
        await template.get_zt_pool(date(2026, 11, 20))
    with pytest.raises(NotImplementedError):
        await template.fetch_latest()
    with pytest.raises(NotImplementedError):
        await template.get_calendar()


def test_start_reports_unknown_configured_source() -> None:
    import asyncio

    async def run() -> None:
        container = MarketDataContainer(Settings(marketdata_source="no_such_source"))
        with pytest.raises(ValueError, match="未知数据源"):
            await container.start()
        assert container.quote_port is None

    asyncio.run(run())


def test_start_reports_unknown_depth_source() -> None:
    """五档源名写错也要在装配期说清，不能安静退回腾讯。"""
    import asyncio

    async def run() -> None:
        container = MarketDataContainer(
            Settings(marketdata_depth_source="no_such_depth", em_edge_enabled=False)
        )
        with pytest.raises(ValueError, match="未知数据源") as excinfo:
            await container.start()
        assert "no_such_depth" in str(excinfo.value)
        assert container.depth_port is None

    asyncio.run(run())


@pytest.mark.asyncio
async def test_depth_source_is_configurable_via_plugin() -> None:
    """五档源按 marketdata_depth_source 从注册表选，而不是写死腾讯。"""
    spec = "app.marketdata.infrastructure.tencent:TencentAdapter"
    settings = Settings(
        marketdata_depth_source="depth_alt",
        marketdata_source_plugins=f"depth_alt={spec}",
        em_edge_enabled=False,
    )
    container = MarketDataContainer(settings)
    await container.start()
    try:
        assert isinstance(container.depth_port._port, TencentAdapter)
        # 该源实现了 get_depths，快照可以复用同一个对象
        assert container.depth_batch_port is container.depth_port
    finally:
        await container.stop()


@pytest.mark.asyncio
async def test_default_wiring_matches_previous_types() -> None:
    # 钉死 legacy：本机 `.env` 可能把 SOURCE_ROUTING_MODE 设成 routed（开发用），
    # 但这条断言守的是「代码默认装配与 P1 一致」，不能被运行环境改写。
    settings = Settings(source_routing_mode="legacy", em_edge_enabled=False)  # 测试进程不装全局 DNS 补丁
    container = MarketDataContainer(settings)
    await container.start()
    try:
        # 主源 / 五档源（默认仍是腾讯，行为不变）
        assert isinstance(container.eastmoney, EastmoneyAdapter)
        assert isinstance(container.depth_port._port, TencentAdapter)
        assert container.depth_batch_port is container.depth_port
        # 行情链：ListingAwareQuotePort(LockedFirstQuote(db, LegacyQuoteFailover(东财, 腾讯)))
        # item 190：最外层按上市位置重算涨跌停价（拿不到上市日时结果与原来一致）
        assert isinstance(container.quote_port, ListingAwareQuotePort)
        assert container.quote_port._listing is container.listing
        locked = container.quote_port._inner
        assert isinstance(locked, LockedFirstQuote)
        # 读路径统一套 SwitchablePort：legacy 侧保持 P1 逐项一致，routed 侧可即时切入
        assert isinstance(locked._live, SwitchablePort)
        quote_chain = locked._live._legacy
        assert isinstance(quote_chain, LegacyQuoteFailover)
        assert isinstance(quote_chain._primary, EastmoneyAdapter)
        assert isinstance(quote_chain._secondary, TencentAdapter)
        # K 线链：LockedFirstKline(db, LegacyKlineFailover(东财, 腾讯, 新浪))
        assert isinstance(container.kline_port, LockedFirstKline)
        kline_chain = container.kline_port._live._legacy
        assert isinstance(kline_chain, LegacyKlineFailover)
        assert [type(port) for port in kline_chain._ports] == [
            EastmoneyAdapter,
            TencentAdapter,
            SinaKlineAdapter,
        ]
        # P5.2：日历接的是回退链，不是裸主源（东财指数日线被封时日历仍可用）
        assert container.calendar is not None
        assert container.calendar._kline is container.source_kline_port
        # 资讯：顺序即归并优先级
        assert [type(source) for source in container.news_sources] == [
            ClsNewsAdapter,
            WscnNewsAdapter,
            ThsNewsAdapter,
        ]
        assert container.snapshot_port is not None
        assert container.get_zt_pool is not None
        assert container.get_stock_profile is not None
    finally:
        await container.stop()


@pytest.mark.asyncio
async def test_primary_source_must_cover_the_read_surface() -> None:
    """主源要能撑起行情/快照/排行/个股详情；能力不够时启动就说清缺什么。"""
    container = MarketDataContainer(
        Settings(marketdata_source="tencent", em_edge_enabled=False)
    )
    with pytest.raises(ValueError) as excinfo:
        await container.start()
    message = str(excinfo.value)
    assert "tencent" in message
    assert "get_zt_pool" in message
    assert "template.py" in message


@pytest.mark.asyncio
async def test_primary_source_is_configurable_via_plugin() -> None:
    """外部源登记为 `name=module:Class` 后，主源与降级链都按配置装配。"""
    spec = "app.marketdata.infrastructure.eastmoney:EastmoneyAdapter"
    settings = Settings(
        marketdata_source="em_alt",
        marketdata_fallback_sources="sina",
        marketdata_source_plugins=f"em_alt={spec}",
        source_routing_mode="legacy",
        em_edge_enabled=False,
    )
    container = MarketDataContainer(settings)
    await container.start()
    try:
        assert isinstance(container.primary, EastmoneyAdapter)
        # 新浪没有 get_quote → 行情链只剩主源本身
        assert isinstance(container.quote_port, ListingAwareQuotePort)
        locked = container.quote_port._inner
        assert isinstance(locked, LockedFirstQuote)
        assert locked._live._legacy is container.primary
        # 新浪按 capability 换成 SinaKlineAdapter 参与 K 线降级
        kline_chain = container.kline_port._live._legacy
        assert [type(port) for port in kline_chain._ports] == [
            EastmoneyAdapter,
            SinaKlineAdapter,
        ]
    finally:
        await container.stop()


@pytest.mark.asyncio
async def test_legacy_mode_keeps_p1_fallback_chain() -> None:
    """默认 legacy：容器装配与 P1 逐项一致——合并 P2 不能顺手改变线上路由。

    这是 §5.7「SOURCE_ROUTING_MODE=legacy 时四条链路与改造前一致」的对拍断言：
    行情走 LegacyQuoteFailover、K 线走 LegacyKlineFailover、快照仍是主源本身、
    板块兜底仍是新浪、资讯源是裸 adapter（没有健康代理）。
    """
    container = MarketDataContainer(
        Settings(source_routing_mode="legacy", em_edge_enabled=False)
    )
    await container.start()
    try:
        assert container.routed is False
        assert container.routing_mode == "legacy"
        assert isinstance(container.source_quote_port, SwitchablePort)
        assert isinstance(container.source_quote_port._legacy, LegacyQuoteFailover)
        assert isinstance(container.source_kline_port._legacy, LegacyKlineFailover)
        assert container.source_snapshot_port._legacy is container.primary
        assert container.source_sector_flow_port._legacy._port is container.sina
        assert not any(
            isinstance(source, RoutedNewsSource) for source in container.news_sources
        )
    finally:
        await container.stop()


@pytest.mark.asyncio
async def test_routed_mode_swaps_in_capability_routers() -> None:
    """`SOURCE_ROUTING_MODE=routed` 时，各条链路换成按能力选路的端口。"""
    container = MarketDataContainer(
        Settings(source_routing_mode="routed", em_edge_enabled=False)
    )
    await container.start()
    try:
        assert container.routed is True
        assert container.routing_mode == "routed"
        assert container.source_router is not None
        assert isinstance(container.source_quote_port._routed, RoutedQuotePort)
        assert isinstance(container.source_kline_port._routed, RoutedKlinePort)
        # P5.2：routed 模式日历接 RoutedKlinePort，KLINE_INDEX 挂掉自动切备源
        assert container.calendar is not None
        assert container.calendar._kline is container.source_kline_port
        assert isinstance(container.source_snapshot_port._routed, RoutedSnapshotPort)
        assert isinstance(
            container.source_sector_flow_port._routed, RoutedSectorFlowPort
        )
        assert isinstance(container.auction_source._routed, RoutedAuctionPort)
        assert isinstance(container.daily_snapshot_source._routed, RoutedDailySnapshotPort)
        # 资讯是 fanout 能力：每个源各套一层健康代理，而不是合成一个路由器
        assert container.news_sources
        assert all(
            isinstance(source, RoutedNewsSource) for source in container.news_sources
        )
    finally:
        await container.stop()
