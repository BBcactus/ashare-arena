"""合一源目录（Source Catalog）：哪些源、每个源能提供什么。

**代码目录是事实源**：源名、adapter、能力、方法集合都在这里；数据库
（`market_source` / `market_source_capability`）只物化「运行期可调」的
`enabled` / `priority` 与健康快照，目录本身不落库反向覆盖。

纯 domain：只 import 标准库与本域能力枚举，不 import 任何 adapter / ORM / 框架。

两条常见误声明（`docs/design/marketdata-multisource-architecture.md` §4.3）：
- 东财 adapter 有 `get_depth` 但**明确抛 DataUnavailable**（根本不返回五档）→ 不声明 DEPTH；
- 腾讯 `get_index_kline_all` 对北证 50 只回 1 根 → `min_rows=100` + `partial`，
  不能当成等价源。

实现补丁（相对设计稿，见 docs/changelog.md P1 段）：
- `SourceCapabilitySpec.adapter`：同一源不同用途要换类（东财竞价 / 全市场日线快照 /
  交易日历是三个独立 adapter），设计稿的「同源不同用途写两条 SourceSpec」与
  `SourceSpec.name` 作主键冲突，故把「能力级 adapter 覆盖」放在能力项上；
- `SourceSpec.priority`：设计稿只给了 seed 默认优先级（eastmoney=10、tencent=20、
  sina=30、ths=40、cls=10、wscn=20），目录需要一个字段承载它。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import DomainError

SourceMode = Literal["failover", "fanout", "composite"]
Equivalence = Literal["exact", "partial", "derived"]
ProbeTier = Literal["critical", "standard", "slow"]

# adapter spec 统一写全路径：门禁脚本、插件覆盖、`registry.resolve` 都用同一口径。
EASTMONEY = "app.marketdata.infrastructure.eastmoney:EastmoneyAdapter"
EASTMONEY_AUCTION = "app.marketdata.infrastructure.auction_source:EastmoneyAuctionAdapter"
EASTMONEY_DAILY = (
    "app.marketdata.infrastructure.daily_snapshot_source:EastmoneyDailySnapshotAdapter"
)
EASTMONEY_CALENDAR = "app.marketdata.infrastructure.eastmoney:EastmoneyCalendarAdapter"
TENCENT = "app.marketdata.infrastructure.tencent:TencentAdapter"
ZZSHARE = "app.marketdata.infrastructure.zzshare_source:ZzshareAdapter"
TENCENT_OVERSEAS = "app.marketdata.infrastructure.tencent_overseas:TencentOverseasAdapter"
SINA_SECTOR = "app.marketdata.infrastructure.sina:SinaSectorAdapter"
SINA_KLINE = "app.marketdata.infrastructure.sina:SinaKlineAdapter"
SINA_MINUTE = "app.marketdata.infrastructure.sina_minute:SinaMinuteAdapter"
SINA_AUCTION = "app.marketdata.infrastructure.sina_auction:SinaAuctionAdapter"
SINA_AUCTION_PROCESS = (
    "app.marketdata.infrastructure.sina_auction_process:SinaAuctionProcessAdapter"
)
TENCENT_AUCTION_PROCESS = (
    "app.marketdata.infrastructure.tencent_auction_process:TencentAuctionProcessAdapter"
)
THS_REASON = "app.marketdata.infrastructure.ths:ThsZtReasonAdapter"
THS_POOL = "app.marketdata.infrastructure.ths_pool:ThsPoolAdapter"
SINA_SECTOR_MEMBERS = "app.marketdata.infrastructure.sina_sector_members:SinaSectorMemberAdapter"
THS_SECTOR_MEMBERS = "app.marketdata.infrastructure.ths_sector_members:ThsSectorMemberAdapter"
THS_NEWS = "app.marketdata.infrastructure.news_source:ThsNewsAdapter"
CLS_NEWS = "app.marketdata.infrastructure.news_source:ClsNewsAdapter"
WSCN_NEWS = "app.marketdata.infrastructure.news_source:WscnNewsAdapter"


@dataclass(frozen=True, slots=True)
class SourceCapabilitySpec:
    """一个源在某个能力上的声明。

    `methods` 是该能力在 **adapter 上真实存在**的方法名（门禁逐个 hasattr 校验）；
    `mode` 决定 P2 路由器怎么用多个源：failover=按优先级换源、fanout=并发合并、
    composite=端点内不同能力各自路由；
    `equivalence` 说明替代源与主源的口径关系，`partial` 必须配 `limitations`；
    `min_rows` 是「空/太少也算失败」的下限（腾讯北证 50 只回 1 根就是靠它识别）；
    `allow_empty` 用于涨停池、资讯这类**合法的空结果**，不能把空当故障。
    """

    capability: DataCapability
    methods: tuple[str, ...]
    mode: SourceMode = "failover"
    equivalence: Equivalence = "exact"
    limitations: tuple[str, ...] = ()
    min_rows: int | None = None
    allow_empty: bool = False
    probe_tier: ProbeTier = "standard"
    probe_method: str | None = None
    adapter: str | None = None
    """能力级 adapter 覆盖；None = 用 `SourceSpec.adapter`（见模块 docstring）。"""

    priority: int | None = None
    """能力级优先序；None = 用 `SourceSpec.priority`。

    优先级本就是「源 × 能力」维度的事实（同一源在不同能力上可能主也可能备），
    数据库 `market_source_capability` 早就按 (source, capability) 存 priority，
    代码目录此前只有源级字段，导致「新浪是竞价过程主源、腾讯是备源」这类
    **与整体源优先级相反**的能力无法在目录里表达。生效顺序见 `effective_priority`。
    """


@dataclass(frozen=True, slots=True)
class SourceSpec:
    """一个行情源的目录项。`name` 是配置/落库口径的稳定 id。"""

    name: str
    label: str
    adapter: str
    capabilities: tuple[SourceCapabilitySpec, ...]
    priority: int = 100


BUILTIN_SOURCES: tuple[SourceSpec, ...] = (
    SourceSpec(
        name="eastmoney",
        label="东财",
        adapter=EASTMONEY,
        priority=10,
        capabilities=(
            SourceCapabilitySpec(
                DataCapability.QUOTE,
                ("get_quote", "get_quotes"),
                probe_tier="critical",
                probe_method="quotes",
            ),
            SourceCapabilitySpec(
                DataCapability.INDEX_QUOTE,
                ("get_index_quotes", "fetch_index_quotes"),
                probe_method="index_quotes",
            ),
            # 不声明 DEPTH：有方法但明确不返回五档，声明了会让路由器把请求发给它再失败。
            SourceCapabilitySpec(
                DataCapability.KLINE_STOCK,
                ("get_kline_daily",),
                probe_tier="critical",
                probe_method="kline",
            ),
            SourceCapabilitySpec(
                DataCapability.KLINE_INDEX,
                ("get_index_kline",),
                probe_method="index_kline",
            ),
            SourceCapabilitySpec(
                DataCapability.KLINE_INDEX_ALL,
                ("get_index_kline_all",),
                probe_method="index_kline",
            ),
            SourceCapabilitySpec(
                DataCapability.DAILY_KLINE,
                ("get_daily_kline",),
                probe_method="kline",
            ),
            SourceCapabilitySpec(
                DataCapability.DAILY_SNAPSHOT,
                ("get_daily_snapshot",),
                adapter=EASTMONEY_DAILY,
                probe_tier="slow",
            ),
            SourceCapabilitySpec(
                DataCapability.MINUTE,
                ("get_minute_bars",),
                probe_method="minute",
            ),
            SourceCapabilitySpec(
                DataCapability.INDEX_MINUTE,
                ("get_index_minute_bars",),
                probe_method="minute",
            ),
            SourceCapabilitySpec(
                DataCapability.AUCTION,
                ("fetch_auction",),
                adapter=EASTMONEY_AUCTION,
                probe_method="auction",
            ),
            SourceCapabilitySpec(
                DataCapability.POOL_SNAPSHOT,
                ("get_zt_pool", "get_zb_pool", "get_dt_pool", "get_sprint_pool"),
                allow_empty=True,
                probe_tier="critical",
                probe_method="pool",
            ),
            SourceCapabilitySpec(
                DataCapability.LHB,
                ("get_dragon_tiger", "get_lhb_detail"),
                probe_tier="slow",
                probe_method="lhb",
            ),
            SourceCapabilitySpec(
                DataCapability.SECTOR_LIST,
                ("get_sector_flow",),
                probe_method="sector_list",
            ),
            SourceCapabilitySpec(
                DataCapability.SECTOR_FLOW,
                ("get_sector_flow", "get_sector_flow_history"),
                probe_method="sector_flow_history",
            ),
            # 题材（themes）由成分 + 资金流派生，采集侧真正用的是 get_stock_themes。
            SourceCapabilitySpec(
                DataCapability.SECTOR_MEMBERS,
                ("get_sector_members", "get_stock_themes"),
                probe_method="members",
            ),
            SourceCapabilitySpec(
                DataCapability.STOCK_FLOW,
                ("get_stock_flows",),
                probe_method="flows",
            ),
            SourceCapabilitySpec(
                DataCapability.RANKING,
                ("get_ranking", "get_ranking_page"),
            ),
            SourceCapabilitySpec(
                DataCapability.SECURITY_MASTER,
                ("get_security_master",),
                probe_method="share_capital",
            ),
            SourceCapabilitySpec(
                DataCapability.STOCK_EXTRAS,
                ("get_stock_extras",),
            ),
            # 不声明 NEWS：东财的 get_news(topic, since) 是资讯查询，不实现
            # NewsSourcePort.fetch_latest，资讯扇出仍由 cls/wscn/ths 承担。
            SourceCapabilitySpec(
                DataCapability.OVERSEAS_KLINE,
                ("get_overseas_kline",),
                probe_tier="slow",
                probe_method="overseas",
            ),
            SourceCapabilitySpec(
                DataCapability.MARGIN,
                ("get_margin_trades",),
                probe_tier="slow",
                probe_method="margin",
            ),
            SourceCapabilitySpec(
                DataCapability.CALENDAR,
                ("get_calendar", "refresh"),
                adapter=EASTMONEY_CALENDAR,
            ),
        ),
    ),
    SourceSpec(
        name="tencent",
        label="腾讯",
        adapter=TENCENT,
        priority=20,
        capabilities=(
            SourceCapabilitySpec(
                DataCapability.QUOTE,
                ("get_quote", "get_quotes"),
                probe_tier="critical",
                probe_method="quotes",
            ),
            SourceCapabilitySpec(
                DataCapability.DEPTH,
                ("get_depth", "get_depths"),
                probe_tier="critical",
                probe_method="depth",
            ),
            # 竞价**过程**备源（S2）：主源是新浪，本项靠能力级 priority 落在后面。
            # 量是手（×100 折股，有 ±50 股四舍五入误差），未匹配量推不出，
            # 所以是 partial 而不是 exact。
            SourceCapabilitySpec(
                DataCapability.AUCTION_PROCESS,
                ("fetch_auction_process",),
                adapter=TENCENT_AUCTION_PROCESS,
                equivalence="partial",
                limitations=(
                    "量以手为单位，折股有 ±50 股四舍五入误差",
                    "不提供未匹配量（unmatched_volume 恒为 NULL）",
                ),
                probe_tier="critical",
                probe_method="auction_process",
            ),
            # 只覆盖 `INDEX_SYMBOLS` 的 6 个指数（上证/深成/创业板/科创50/北证50/
            # 沪深300），其余 secid 由 adapter 抛 SourceNotApplicable（路由跳过、
            # 不冷却）。不支持成交额/昨收，故是 partial 而非 exact。
            SourceCapabilitySpec(
                DataCapability.INDEX_QUOTE,
                ("get_index_quotes", "fetch_index_quotes"),
                equivalence="partial",
                limitations=("仅 6 个指数",),
                probe_method="index_quotes",
            ),
            SourceCapabilitySpec(
                DataCapability.KLINE_STOCK,
                ("get_kline_daily",),
                probe_tier="critical",
                probe_method="kline",
            ),
            SourceCapabilitySpec(
                DataCapability.KLINE_INDEX,
                ("get_index_kline",),
                probe_method="index_kline",
            ),
            # 北证 50 只回 1 根：明确 partial + 下限，P2 路由才能判定为不可用而非成功。
            SourceCapabilitySpec(
                DataCapability.KLINE_INDEX_ALL,
                ("get_index_kline_all",),
                equivalence="partial",
                limitations=("北证50只回1根",),
                min_rows=100,
                probe_method="index_kline",
            ),
            # 个股区间日线（P5.4）：主列口径不复权原价；上游不给成交额，
            # `amount` 只能是 NULL（D5：缺失不派生）。单页约 640 根，adapter 自动翻页。
            SourceCapabilitySpec(
                DataCapability.DAILY_KLINE,
                ("get_daily_kline",),
                equivalence="partial",
                limitations=(
                    "无成交额（amount 恒为 NULL）",
                    "单页上限约 640 根（adapter 向前翻页）",
                    "不复权原价，无复权派生列",
                ),
                probe_method="kline",
            ),
            # 只等价美/港 5 个指数（道指/纳指100/标普500/恒生/国企）；
            # 日经/韩国/德国/英国腾讯不提供，adapter 直接 SourceNotApplicable 回落东财。
            SourceCapabilitySpec(
                DataCapability.OVERSEAS_KLINE,
                ("get_overseas_kline",),
                adapter=TENCENT_OVERSEAS,
                equivalence="partial",
                limitations=(
                    "仅美/港 5 个指数（DJIA/NDX/SPX/HSI/HSCEI）",
                    "港股指数上游无成交量（只有成交额），volume 为 None",
                    "美股指数无成交额，amount 为 None",
                ),
                probe_tier="slow",
                probe_method="overseas",
            ),
        ),
    ),
    SourceSpec(
        name="sina",
        label="新浪",
        adapter=SINA_SECTOR,
        priority=30,
        capabilities=(
            SourceCapabilitySpec(
                DataCapability.SECTOR_LIST,
                ("get_sector_flow",),
                equivalence="partial",
                limitations=("无主力净流入", "无涨停家数", "无概念板块"),
                probe_method="sina_sector",
            ),
            SourceCapabilitySpec(
                DataCapability.SECTOR_FLOW,
                ("get_sector_flow",),
                equivalence="partial",
                limitations=("无主力净流入", "无涨停家数", "无概念板块"),
                probe_method="sina_sector",
            ),
            SourceCapabilitySpec(
                DataCapability.KLINE_INDEX,
                ("get_index_kline",),
                adapter=SINA_KLINE,
                equivalence="partial",
                limitations=("仅 6 个指数", "无成交额"),
                probe_method="sina_kline",
            ),
            SourceCapabilitySpec(
                DataCapability.KLINE_INDEX_ALL,
                ("get_index_kline_all",),
                adapter=SINA_KLINE,
                equivalence="partial",
                limitations=("仅 6 个指数", "无成交额"),
                probe_method="sina_kline",
            ),
            # 分时：只有 1/5 分钟两档、最多 1023 根（约 21 个交易日），
            # 但量=股、额=元，与仓库口径完全一致，是本批最干净的点。
            SourceCapabilitySpec(
                DataCapability.MINUTE,
                ("get_minute_bars",),
                adapter=SINA_MINUTE,
                equivalence="exact",
                limitations=("只支持 1/5 分钟周期", "最多 1023 根（约 21 个交易日）"),
                probe_method="minute",
            ),
            # 竞价：批量快照自算，单次 120 只上限、并发 4–6 压 09:25–09:30 窗口。
            SourceCapabilitySpec(
                DataCapability.AUCTION,
                ("fetch_auction",),
                adapter=SINA_AUCTION,
                equivalence="exact",
                limitations=("单次 120 只（上游上限，全市场约 45 个请求）",),
                probe_tier="critical",
                probe_method="auction",
            ),
            # 竞价**过程**主源（S2）：09:15–09:25 每 20 秒一帧的虚拟匹配价/量 + 五档。
            # priority=10 让它在 AUCTION_PROCESS 上排在腾讯（源级 20）前面——同一份数据
            # 新浪是逐帧真值、腾讯是手取整，路由/采集都该优先新浪。
            SourceCapabilitySpec(
                DataCapability.AUCTION_PROCESS,
                ("fetch_auction_process",),
                adapter=SINA_AUCTION_PROCESS,
                equivalence="exact",
                limitations=(
                    "单次 120 只（上游上限，全市场约 45 个请求）",
                    "未匹配量推不出（两侧量恒相等，恒为 NULL）",
                ),
                priority=10,
                probe_tier="critical",
                probe_method="auction_process",
            ),
            # 板块成分（P4b，行业部分）：东财 push2 clist 持续 TLS 断连，新浪
            # `Market_Center.getHQNodeData` 是 JSON、每页 100 只。**只做行业，没有概念**；
            # 东财 BKxxxx 入参靠 sector_code_map.json 按名称映射到 new_*，映射不到的抛
            # `SourceNotApplicable`（让路由换源，不返回空）。
            SourceCapabilitySpec(
                DataCapability.SECTOR_MEMBERS,
                ("get_sector_flow", "get_sector_members"),
                adapter=SINA_SECTOR_MEMBERS,
                equivalence="partial",
                limitations=(
                    "只有行业板块，没有概念板块",
                    "停牌股价格缺值时按 0 落（端口契约非空字段）",
                    "东财 BKxxxx 需经板块映射表按名称对齐",
                ),
                probe_method="members",
            ),
        ),
    ),
    SourceSpec(
        name="ths",
        label="同花顺",
        adapter=THS_REASON,
        priority=40,
        capabilities=(
            SourceCapabilitySpec(
                DataCapability.ZT_REASON,
                ("get_zt_reasons",),
                probe_method="reasons",
            ),
            SourceCapabilitySpec(
                DataCapability.NEWS,
                ("fetch_latest",),
                mode="fanout",
                allow_empty=True,
                adapter=THS_NEWS,
                probe_method="news",
            ),
            # 三池（P4b）：同花顺 `dataapi/limit_up/*` 是 JSON，价格原始价（**不 ×1000**）、
            # 量是股（**不是手**）。缺成交额 / 行业 / 跌停连跌天数，由适配器的补字段钩子
            # （腾讯行情 / securities / 本地 dt_pool）填，故 `partial`。没有强势股池
            # `get_sprint_pool`，不声明该方法（路由会跳过）。
            SourceCapabilitySpec(
                DataCapability.POOL_SNAPSHOT,
                ("get_zt_pool", "get_zb_pool", "get_dt_pool"),
                adapter=THS_POOL,
                equivalence="partial",
                limitations=(
                    "无成交额（amount）→ 腾讯批量行情补",
                    "无行业（hybk 恒 null）→ securities.board 补",
                    "跌停池无连跌天数 → 本地 dt_pool 历史累计",
                    "无强势股池 get_sprint_pool",
                ),
                allow_empty=True,
                probe_tier="critical",
                probe_method="pool",
            ),
            # 板块成分（P4b，概念部分）：新浪只有行业，概念只能同花顺 HTML 详情页。
            # 页面 GBK、每页 20 行、成交额带「亿/万」后缀，解析脆弱点见
            # `infrastructure/ths_sector_members.py` 模块 docstring。
            SourceCapabilitySpec(
                DataCapability.SECTOR_MEMBERS,
                ("get_sector_flow", "get_sector_members"),
                adapter=THS_SECTOR_MEMBERS,
                equivalence="partial",
                limitations=(
                    "HTML 表格页（GBK、每页 20 行），表头/分页改版即失配",
                    "成交额带「亿/万」后缀，需换算成元",
                    "缺失值 `--` 按 0 落（端口契约非空字段）",
                    "东财 BKxxxx 需经板块映射表按名称对齐",
                ),
                probe_method="members",
            ),
        ),
    ),
    SourceSpec(
        name="zzshare",
        label="自在量化",
        adapter=ZZSHARE,
        priority=50,
        capabilities=(
            SourceCapabilitySpec(
                DataCapability.DAILY_KLINE,
                ("get_daily_kline",),
                equivalence="partial",
                limitations=(
                    "第三方聚合站：单股区间单页 1000 根、最长 1500 自然日",
                    "只有不复权原价（candle_mode=0），无 qfq/hfq 派生列",
                ),
                probe_method="kline",
            ),
            SourceCapabilitySpec(
                DataCapability.DAILY_SNAPSHOT,
                ("get_daily_snapshot",),
                equivalence="partial",
                limitations=(
                    "第三方聚合站：匿名 30 次/分钟，适配器内部按 2s 节流",
                    "只有日频数据，不提供盘中实时（实时接口要 token）",
                ),
                min_rows=1000,
                probe_tier="slow",
            ),
        ),
    ),
    SourceSpec(
        name="cls",
        label="财联社",
        adapter=CLS_NEWS,
        priority=10,
        capabilities=(
            SourceCapabilitySpec(
                DataCapability.NEWS,
                ("fetch_latest",),
                mode="fanout",
                allow_empty=True,
                probe_method="news",
            ),
        ),
    ),
    SourceSpec(
        name="wscn",
        label="华尔街见闻",
        adapter=WSCN_NEWS,
        priority=20,
        capabilities=(
            SourceCapabilitySpec(
                DataCapability.NEWS,
                ("fetch_latest",),
                mode="fanout",
                allow_empty=True,
                probe_method="news",
            ),
        ),
    ),
)

_BY_NAME: dict[str, SourceSpec] = {spec.name: spec for spec in BUILTIN_SOURCES}


def source_spec(name: str) -> SourceSpec:
    """按源名取目录项；未知源报错列出全部可用源（启动期错误要能直接定位）。"""
    spec = _BY_NAME.get(name)
    if spec is None:
        raise ValueError(
            f"未知数据源：{name!r}；可用数据源：{', '.join(sorted(_BY_NAME))}"
        )
    return spec


def capability_spec(name: str, capability: DataCapability) -> SourceCapabilitySpec:
    """按 (源, 能力) 取声明；源不提供该能力时列出它真正提供的能力。"""
    spec = source_spec(name)
    for item in spec.capabilities:
        if item.capability is capability:
            return item
    available = ", ".join(sorted(cap.capability.value for cap in spec.capabilities))
    raise ValueError(
        f"数据源 {name} 不提供 {capability.name}（{capability.value}）能力；"
        f"它提供：{available}"
    )


def supports_capability(name: str, capability: DataCapability) -> bool:
    spec = _BY_NAME.get(name)
    return spec is not None and any(
        item.capability is capability for item in spec.capabilities
    )


def effective_priority(name: str, capability: DataCapability) -> int:
    """(源, 能力) 的生效优先序：能力级 priority 覆盖源级，小者优先。"""
    spec = source_spec(name)
    declared = next(
        (item for item in spec.capabilities if item.capability is capability), None
    )
    if declared is not None and declared.priority is not None:
        return declared.priority
    return spec.priority


def sources_for(capability: DataCapability) -> list[str]:
    """该能力下的源名，按**生效**优先级排序（同优先级保持目录顺序，结果可复现）。"""
    matched = [
        spec for spec in BUILTIN_SOURCES
        if any(item.capability is capability for item in spec.capabilities)
    ]
    matched.sort(key=lambda spec: effective_priority(spec.name, capability))
    return [spec.name for spec in matched]


class SourceCatalogUnavailable(DomainError):
    """源目录表不存在（迁移未跑）——管理端应返回 503，而不是空列表。"""

    code = "datasource.catalog_unavailable"
    http_status = 503


@dataclass(frozen=True, slots=True)
class CapabilityView:
    """管理端/应用层看到的「源 × 能力」只读视图（不含 ORM 对象）。"""

    capability: DataCapability
    equivalence: Equivalence
    limitations: tuple[str, ...]
    min_rows: int | None
    allow_empty: bool
    enabled: bool
    priority: int


@dataclass(frozen=True, slots=True)
class SourceView:
    name: str
    label: str
    enabled: bool
    priority: int
    capabilities: tuple[CapabilityView, ...]

    def capability(self, capability: DataCapability) -> CapabilityView | None:
        for item in self.capabilities:
            if item.capability is capability:
                return item
        return None


class SourceCatalogPort(Protocol):
    """源目录的只读端口：代码目录 + DB 物化的 `enabled` / `priority`。

    实现方（infrastructure）负责合并两层；调用方不关心源定义在代码还是库里。
    """

    async def sources(self) -> list[SourceView]: ...

    async def source_order(self, capability: DataCapability) -> list[str]:
        """该能力下启用的源，按生效优先级排序（路由默认顺序）。"""
        ...

    async def endpoint_options(self, capability: DataCapability) -> list[str]:
        """端点可选源（与 `source_order` 同源，语义化别名，禁用源不出现）。"""
        ...


class SourceCatalogAdminPort(SourceCatalogPort, Protocol):
    """管理端写端口：只改运行期可调项，代码事实（methods/mode/adapter）不可写。"""

    async def set_source(
        self,
        name: str,
        *,
        enabled: bool,
        notes: str | None,
        actor_id: str,
        actor_name: str,
    ) -> SourceView: ...

    async def set_capability(
        self,
        source: str,
        capability: DataCapability,
        *,
        enabled: bool,
        priority: int,
        actor_id: str,
        actor_name: str,
    ) -> CapabilityView: ...


class BuiltinSourceCatalog:
    """只用代码目录的端口实现（无 DB / 测试 / 启动早期）；DB 实现见 infrastructure。"""

    async def sources(self) -> list[SourceView]:
        return [
            SourceView(
                name=spec.name,
                label=spec.label,
                enabled=True,
                priority=spec.priority,
                capabilities=tuple(
                    CapabilityView(
                        capability=item.capability,
                        equivalence=item.equivalence,
                        limitations=item.limitations,
                        min_rows=item.min_rows,
                        allow_empty=item.allow_empty,
                        enabled=True,
                        priority=effective_priority(spec.name, item.capability),
                    )
                    for item in spec.capabilities
                ),
            )
            for spec in BUILTIN_SOURCES
        ]

    async def source_order(self, capability: DataCapability) -> list[str]:
        return sources_for(capability)

    async def endpoint_options(self, capability: DataCapability) -> list[str]:
        return await self.source_order(capability)


__all__ = [
    "BUILTIN_SOURCES",
    "BuiltinSourceCatalog",
    "CapabilityView",
    "SourceCapabilitySpec",
    "SourceCatalogAdminPort",
    "SourceCatalogPort",
    "SourceCatalogUnavailable",
    "SourceSpec",
    "SourceView",
    "capability_spec",
    "effective_priority",
    "source_spec",
    "sources_for",
    "supports_capability",
]
