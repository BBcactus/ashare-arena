"""数据接口端点注册表（`docs/admin-console.md` §3.5，切片 C 后半）。

**端点清单是代码事实，不落表**：数据源 × 端点（行情 / 五档 / K 线 / 涨停池 / 龙虎榜 …）
由各适配器与 `DataScheduler` 的任务表决定，写进库里只会两边漂移，还要一份迁移。
后台只把**可调参数**（`enabled` / `interval_seconds` / `timeout_ms` / `max_retries` /
`degradation` / daily 端点的 `at`）读写到 `config` 表的 `collection.<端点id>.*`，走切片 C 同一套配置服务
（乐观锁 + `audit_log`），不另写一套配置读写。

为什么放 `system` 域而不是 `marketdata`：
- 注册表描述的是「平台采集治理」（谁能被调度、多久采、失败降级到谁），与
  `DataScheduler`（system）、配置中心（system）、后台路由（system）同域；
- 放 `marketdata` 会让 system 反向依赖 marketdata 的 application（跨限界上下文），
  或让 marketdata 依赖 system 的配置端口，两种都会打破 §1「依赖单向」；
- 端口本身（东财 / 腾讯 / 新浪 / 同花顺）仍是 marketdata 的事实，这里只引用名字。

口径约束（不可被本页参数破坏，见 `docs/collection-schedule.md` §五）：
- 竞价只在 09:25–09:31 窗口内有效，涨停池 15:05 前不是最终版，龙虎榜盘后当晚才陆续发布，
  财联社不翻页必须定时落库——所以**时点只能在铁律窗口内往后调**：每个 daily 端点带
  `at_min` / `at_max` 硬边界（校验不过直接 422），`seal` 因为一天四个时点、单个 `at`
  表达不了而整体不开放时点编辑；
- 降级链只允许写入**真实存在的适配器**（如五档只有腾讯：东财明确拒绝返回五档，
  新浪目前只有指数 K 线适配器），不凭空造源。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import time
from typing import Any

from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import InvalidArgument, NotFound

# 权限点：迁移 `20261120_b7c1d2e3f4a5_admin_auth` 已种子，不新增
READ_PERMISSION = "datasource:endpoint:read"
WRITE_PERMISSION = "datasource:endpoint:write"
RUN_PERMISSION = "datasource:task:run"

# 配置分组：本页所有可调参数统一落 `collection.*`
CONFIG_GROUP = "collection"

# 审计口径（写操作 append-only）
AUDIT_PROBE_ACTION = "datasource.probe"
AUDIT_RUN_ACTION = "datasource.run"
AUDIT_SUBJECT_TYPE = "datasource_endpoint"

PARAM_ENABLED = "enabled"
PARAM_INTERVAL = "interval_seconds"
PARAM_TIMEOUT = "timeout_ms"
PARAM_RETRIES = "max_retries"
PARAM_DEGRADATION = "degradation"
PARAM_AT = "at"

# 数据源 id → 展示名。顺序即后台分组顺序。
SOURCE_LABELS: dict[str, str] = {
    "eastmoney": "东财",
    "tencent": "腾讯",
    "sina": "新浪",
    "ths": "同花顺",
    "cls": "财联社",
    "wscn": "华尔街见闻",
}

SCHEDULE_DAILY = "daily"
SCHEDULE_INTERVAL = "interval"
SCHEDULE_ON_DEMAND = "on_demand"

SCHEDULE_LABELS: dict[str, str] = {
    SCHEDULE_DAILY: "每日时点",
    SCHEDULE_INTERVAL: "周期采集",
    SCHEDULE_ON_DEMAND: "按需读路径",
}

TIMEOUT_MIN_MS = 1_000
TIMEOUT_MAX_MS = 60_000
RETRIES_MIN = 0
RETRIES_MAX = 5

_COMMON_PARAMS = (PARAM_TIMEOUT, PARAM_RETRIES, PARAM_DEGRADATION)
_DAILY_PARAMS = (PARAM_ENABLED, PARAM_AT, *_COMMON_PARAMS)
# seal 一天四个时点，单个 at 表达不了 → 不开放时点，其余参数照旧
_DAILY_PARAMS_LOCKED_AT = (PARAM_ENABLED, *_COMMON_PARAMS)
_INTERVAL_PARAMS = (PARAM_ENABLED, PARAM_INTERVAL, *_COMMON_PARAMS)


def _at_text(moment: time | None) -> str | None:
    """时点的对外口径：统一 `HH:MM`（config 里存字符串，前端 `type=time` 直接可用）。"""
    return moment.strftime("%H:%M") if moment is not None else None


@dataclass(frozen=True, slots=True)
class EndpointSpec:
    """一个可治理的采集/读取端点。

    `job_names` 是 `DataScheduler` 里真实注册的任务名（手动触发与健康记录都按它对上）；
    读路径端点没有调度任务，`job_names` 为空。
    `capability` / `extra_capabilities` 是端点用到的数据能力（P1 起路由键）；
    备用源不再静态列在端点上，由能力反查源目录（见 `SourceCatalogPort`）。
    `probe` 是 infrastructure 侧探活例程的键（见 `datasource_probe.py`）。
    `url` 是该端点**主请求**的上游地址（host+path），只作后台展示；派生端点没有独立
    上游时为 None（不编造）。
    `at_min` / `at_max` 是时点编辑的硬边界（铁律窗口，None=该侧不设界）；
    `at_editable=False` 表示一个 `at` 表达不了它的多个时点（如 seal 一天三次）。
    """

    id: str
    source: str
    kind: str
    description: str
    schedule: str
    probe: str
    at: time | None = None
    at_min: time | None = None
    at_max: time | None = None
    at_editable: bool = True
    url: str | None = None
    interval_seconds: float | None = None
    #: 调度端点的默认开关（`collection.<id>.enabled` 未配置时用它）。默认 False 表示
    #: 「先 shadow，管理员在「数据接口」页打开才跑」，不是没实现——后台开关即时生效。
    enabled: bool = True
    timeout_ms: int = 15_000
    max_retries: int = 2
    job_names: tuple[str, ...] = ()
    min_interval_seconds: float | None = None
    max_interval_seconds: float | None = None
    note: str | None = None
    # None 只给「本地派生、不直接打上游」的端点（pool_flow / seat-stats）。
    capability: DataCapability | None = None
    extra_capabilities: tuple[DataCapability, ...] = ()
    #: 每周成功一次即可（本周未成功时按交易日补跑）；后台据此显示「每周时点」。
    weekly: bool = False

    @property
    def config_prefix(self) -> str:
        return f"{CONFIG_GROUP}.{self.id}"

    @property
    def editable_params(self) -> tuple[str, ...]:
        if self.schedule == SCHEDULE_INTERVAL:
            return _INTERVAL_PARAMS
        if self.schedule == SCHEDULE_DAILY:
            return _DAILY_PARAMS if self.at_editable else _DAILY_PARAMS_LOCKED_AT
        return _COMMON_PARAMS

    def config_key(self, param: str) -> str:
        return f"{self.config_prefix}.{param}"

    def defaults(self) -> dict[str, Any]:
        values: dict[str, Any] = {
            PARAM_TIMEOUT: self.timeout_ms,
            PARAM_RETRIES: self.max_retries,
            # 降级链默认空：可选源由能力目录反查，应用层 build_item 注入 options。
            PARAM_DEGRADATION: [],
        }
        if self.schedule != SCHEDULE_ON_DEMAND:
            values[PARAM_ENABLED] = self.enabled
        if self.schedule == SCHEDULE_INTERVAL:
            values[PARAM_INTERVAL] = self.interval_seconds
        if self.schedule == SCHEDULE_DAILY and self.at_editable and self.at is not None:
            values[PARAM_AT] = _at_text(self.at)
        return values

    def limits(self) -> dict[str, dict[str, Any]]:
        """可编辑参数的取值范围（前端据此做控件，后端也照它校验）。"""
        limits: dict[str, dict[str, Any]] = {
            PARAM_TIMEOUT: {"min": TIMEOUT_MIN_MS, "max": TIMEOUT_MAX_MS},
            PARAM_RETRIES: {"min": RETRIES_MIN, "max": RETRIES_MAX},
            # options 由应用层按能力目录注入（domain 不再持有静态源清单）。
            PARAM_DEGRADATION: {"options": []},
        }
        if self.schedule != SCHEDULE_ON_DEMAND:
            limits[PARAM_ENABLED] = {}
        if self.schedule == SCHEDULE_INTERVAL:
            limits[PARAM_INTERVAL] = {
                "min": self.min_interval_seconds,
                "max": self.max_interval_seconds,
                # 下限不是审美：是上游限流下限，低于它会被封 IP，必须拒绝保存
                "reason": "低于数据源限流下限会触发限流/断连",
            }
        if self.schedule == SCHEDULE_DAILY and self.at_editable:
            # 只给真正存在的边界：None 的一侧前端不渲染 min/max，后端也不校验
            at_limits: dict[str, Any] = {}
            if self.at_min is not None:
                at_limits["min"] = _at_text(self.at_min)
            if self.at_max is not None:
                at_limits["max"] = _at_text(self.at_max)
            limits[PARAM_AT] = at_limits
        return limits


def _daily(
    id: str,
    source: str,
    kind: str,
    at: time,
    probe: str,
    *,
    description: str,
    capability: DataCapability | None = None,
    url: str | None = None,
    extra_capabilities: tuple[DataCapability, ...] = (),
    at_min: time | None = None,
    at_max: time | None = None,
    at_editable: bool = True,
    job_names: tuple[str, ...] = (),
    note: str | None = None,
    weekly: bool = False,
) -> EndpointSpec:
    return EndpointSpec(
        id=id,
        source=source,
        kind=kind,
        description=description,
        schedule=SCHEDULE_DAILY,
        probe=probe,
        at=at,
        at_min=at_min,
        at_max=at_max,
        at_editable=at_editable,
        url=url,
        job_names=job_names,
        note=note,
        capability=capability,
        extra_capabilities=extra_capabilities,
        weekly=weekly,
    )


# 顺序 = 后台表格顺序 = 交易日时间轴顺序
ENDPOINTS: tuple[EndpointSpec, ...] = (
    _daily(
        "security_status",
        "eastmoney",
        "风险警示板 ST",
        time(8, 30),
        "security_status",
        capability=DataCapability.SECURITY_MASTER,
        description=(
            "盘前取东财风险警示板（fs=m:0+f:4,m:1+f:4，约 1–2 页），"
            "把新戴帽的票 is_st 翻正；完整列表才清 false"
        ),
        url="https://push2.eastmoney.com/api/qt/clist/get",
        at_min=time(8, 0),
        at_max=time(9, 15),
        job_names=("security-status",),
        note=(
            "盘前只需要 ST 正确，不需要全市场 59 页；名称/板块/股本留给 15:06 的全量。"
            "列表被截断或上游失败时只置 true、不清 false（一次抖动把全市场 ST 洗成非 ST 是"
            "静默漏排，比漏更新更严重）；命中/变更同时写 dim_stock_status_history。"
        ),
    ),
    _daily(
        "auction",
        "eastmoney",
        "集合竞价快照",
        time(9, 25, 5),
        "auction",
        capability=DataCapability.AUCTION,
        description="东财 clist 全市场，落 auction_daily",
        url="https://push2.eastmoney.com/api/qt/clist/get",
        at_min=time(9, 25),
        at_max=time(9, 31),
        job_names=("auction-snapshot",),
        note="只在 09:25–09:31 窗口内有效，时点外触发用例自己跳过（不伪造）",
    ),
    _daily(
        "seal",
        "eastmoney",
        "封单快照",
        time(10, 0),
        "quotes",
        capability=DataCapability.QUOTE,
        description="池子并集封单额，落 seal_snapshot",
        url="https://push2ex.eastmoney.com/getTopicZTPool",
        at_editable=False,
        job_names=("seal:10:00", "seal:11:00", "seal:13:30", "seal:14:30", "seal:15:00"),
        note=(
            "一天五个时点（10:00 / 11:00 / 13:30 / 14:30 / 15:00），暂停/恢复对整个端点生效；"
            "单个时点表达不了，故不开放时点编辑"
        ),
    ),
    _daily(
        "pools",
        "eastmoney",
        "涨停 / 炸板 / 跌停池",
        time(15, 5),
        "pool",
        capability=DataCapability.POOL_SNAPSHOT,
        description="落 zt_pool / zb_pool / dt_pool",
        url="https://push2ex.eastmoney.com/getTopicZTPool",
        at_min=time(15, 5),
        job_names=("pools",),
        note="15:05 前不是最终版（铁律 2）",
    ),
    _daily(
        "sprint-pool",
        "eastmoney",
        "强势股池",
        time(15, 6),
        "pool",
        capability=DataCapability.POOL_SNAPSHOT,
        description="落 sprint_pool（当日定格，供盘后 is_final 读库）",
        url="https://push2ex.eastmoney.com/getTopicQSPool",
        at_min=time(15, 5),
        job_names=("sprint-pool",),
        note="上游只认当日口径，不落库的话盘后只能标「盘中快照」",
    ),
    _daily(
        "reasons",
        "ths",
        "涨停原因",
        time(15, 6),
        "reasons",
        capability=DataCapability.ZT_REASON,
        description="同花顺涨停原因，落 zt_reason",
        url="https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool",
        at_min=time(15, 6),
        job_names=("reasons",),
    ),
    _daily(
        "emotion",
        "eastmoney",
        "盘面情绪日表",
        time(15, 7),
        "pool",
        capability=DataCapability.POOL_SNAPSHOT,
        extra_capabilities=(DataCapability.QUOTE,),
        description="池子 + 行情算情绪指标，落 emotion_daily",
        at_min=time(15, 7),
        job_names=("emotion",),
        note="探活走池子端点（情绪指标由池子与行情派生，没有独立上游 URL）",
    ),
    _daily(
        "minute",
        "eastmoney",
        "5 分钟线",
        time(15, 10),
        "minute",
        capability=DataCapability.MINUTE,
        description="池子并集的 5 分钟线，落 kline_minute",
        url="https://push2his.eastmoney.com/api/qt/stock/kline/get",
        at_min=time(15, 10),
        job_names=("minute",),
    ),
    _daily(
        "float_shares",
        "eastmoney",
        "全市场流通股本",
        time(15, 6),
        "share_capital",
        capability=DataCapability.SECURITY_MASTER,
        description=(
            "clist 的 f26 上市日 + f21÷f2 流通股本：新股拿到真实上市日才插入，"
            "已有行刷新 name/market/board/is_st、只补 NULL 上市日、刷股本"
        ),
        url="https://push2.eastmoney.com/api/qt/clist/get",
        at_min=time(15, 5),
        at_max=time(15, 30),
        job_names=("float-shares",),
        weekly=False,
        note=(
            "排行的换手率分母。选股 S1 起改成**日更 15:06**（原 15:15 周更）："
            "必须早于 15:30 的日线定格（KLINE_READY），否则会出现「日线有了、分母还没有」"
            "的空窗；`float_shares_as_of` 每天准确才能修掉「历史回放用最新股本快照」的偏差。"
            "停牌/无价只让股本保持 NULL，上市日照写；已有非空 listed_date 一律不覆盖；"
            "同一次请求还合并 ST 历史区间（dim_stock_status_history）。"
        ),
    ),
    _daily(
        "flows",
        "eastmoney",
        "个股资金流",
        time(15, 20),
        "flows",
        capability=DataCapability.STOCK_FLOW,
        description="池子并集的主子净额，落 stock_flow",
        url="https://push2.eastmoney.com/api/qt/ulist.np/get",
        at_min=time(15, 20),
        job_names=("flows",),
    ),
    _daily(
        "themes",
        "eastmoney",
        "题材标签",
        time(15, 21),
        "themes",
        capability=DataCapability.SECTOR_MEMBERS,
        extra_capabilities=(DataCapability.STOCK_FLOW,),
        description="个股题材 + 题材榜，落 stock_theme / theme_daily",
        url="https://push2.eastmoney.com/api/qt/stock/get",
        at_min=time(15, 21),
        job_names=("themes",),
    ),
    _daily(
        "sector",
        "eastmoney",
        "板块资金流榜",
        time(15, 25),
        "sector_list",
        capability=DataCapability.SECTOR_LIST,
        description="行业/概念板块当日榜，落 sector_daily",
        url="https://push2.eastmoney.com/api/qt/clist/get",
        at_min=time(15, 25),
        job_names=("sector",),
    ),
    _daily(
        "index",
        "eastmoney",
        "指数日线",
        time(15, 30),
        "index_kline",
        capability=DataCapability.KLINE_INDEX_ALL,
        extra_capabilities=(DataCapability.KLINE_INDEX,),
        description="6 条指数增量 upsert，落 index_kline",
        url="https://push2his.eastmoney.com/api/qt/stock/kline/get",
        at_min=time(15, 30),
        job_names=("index",),
    ),
    _daily(
        "indicator",
        "eastmoney",
        "P1 指标物化",
        time(15, 32),
        "kline",
        description=(
            "按指标注册表物化均线/量能倍数/箱体等 P1 指标，落 fact_indicator_daily"
        ),
        at_min=time(15, 30),
        job_names=("indicator",),
        note=(
            "不新增上游请求：只读当日已落库的 kline_daily（15:30 就绪）与 fact_valuation，"
            "产物供 screen_query 的 P1 字段直接读列；首启自动回填 60 个交易日"
        ),
    ),
    _daily(
        "sector_flow",
        "eastmoney",
        "板块资金流历史",
        time(15, 40),
        "sector_flow_history",
        capability=DataCapability.SECTOR_FLOW,
        description="逐板块回填资金流日线，落 sector_flow_daily",
        url="https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get",
        at_min=time(15, 40),
        job_names=("sector-flow",),
    ),
    _daily(
        "sector_flow_recon",
        "eastmoney",
        "板块资金流对拍",
        time(15, 45),
        "sector_flow_history",
        capability=DataCapability.SECTOR_FLOW,
        description="本地 Σ成分股 vs 上游板块资金流逐板块比，结果写 sector_flow_recon（只读不改值）",
        url="https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get",
        # 必须晚于上游 `sector-flow`（15:40 落 sector_flow_daily）；早于 15:40 会把
        # 「上游当天还没落库」误判成对拍缺口
        at_min=time(15, 40),
        job_names=("sector-flow-recon",),
        note=(
            "影子对拍：上游 15:40 落库后跑一次，本地收盘值 vs 上游逐板块比，留 5 天；"
            "默认开（迁 admin 前 env `SECTOR_LIVE_ENABLED=True`），"
            "在「数据接口」页关掉即时生效，不需要改 env / 重启（item 499）"
        ),
    ),
    _daily(
        "members",
        "eastmoney",
        "板块成分股",
        time(16, 0),
        "members",
        capability=DataCapability.SECTOR_MEMBERS,
        description="逐板块成分，落 sector_member",
        url="https://push2.eastmoney.com/api/qt/clist/get",
        at_min=time(16, 0),
        job_names=("members",),
        weekly=True,
        note="**每周成功一次即可**（本周未成功时按交易日补跑）；成分是当前状态快照，变化很慢",
    ),
    _daily(
        "pool_flow",
        "eastmoney",
        "池内资金流",
        time(16, 15),
        "flows",
        description="池子 × 板块成分 × 板块/个股主力净额 聚合，落 pool_flow",
        at_min=time(16, 15),
        job_names=("pool-flow",),
        note=(
            "不新增上游请求：吃当天已落库的 zt_pool/zb_pool/dt_pool(15:05)、stock_flow(15:20)、"
            "sector_flow_daily(15:40)、sector_member(周更，16:00 时点)，故必须排在这四个之后"
        ),
    ),
    _daily(
        "overseas",
        "eastmoney",
        "外盘指数日线",
        time(0, 40),
        "overseas",
        capability=DataCapability.OVERSEAS_KLINE,
        description="21 条外盘指数/期货/汇率日线 upsert，落 overseas_kline",
        url="https://push2his.eastmoney.com/api/qt/stock/kline/get",
        at_min=time(0, 40),
        job_names=(
            "overseas:eu",
            "overseas:us",
            "overseas:asia",
            "overseas:hk",
            "overseas:catchup",
        ),
        note=(
            "日线日期是各市场当地交易日（us_date）。不能统一在 A 股收盘后一把采："
            "恒指 16:00 收、日经 14:00、韩指 14:30、台指 13:30，欧美要到北京次日 "
            "00:30/05:00 才收。调度器按各市场本地收盘时刻（index_catalog.close_at）"
            "排了五个时点，每次只采「已收盘且还没采过」的标的"
        ),
    ),
    _daily(
        "margin",
        "eastmoney",
        "两融余额",
        time(16, 25),
        "margin",
        capability=DataCapability.MARGIN,
        description="东财 datacenter RPTA_RZRQ_LSHJ 最近 5 个交易日逐行，落 margin_trade_daily",
        url="https://datacenter-web.eastmoney.com/api/data/v1/get",
        at_min=time(16, 25),
        job_names=("margin",),
        note=(
            "T+1 发布：取到的最新一行是上一交易日；每轮重写最近 5 个交易日（窗口内漏采下一轮自愈）。"
            "排在 16:30 新鲜度守卫前（16:25 跑）。"
            "北向成交额 / 额度余额 / 两融标的数结构性不可得（2024-08 起停发、额度不再披露、"
            "标的数不在该报表内），三列已从表里删掉，不做 gap"
        ),
    ),
    _daily(
        "lhb",
        "eastmoney",
        "龙虎榜 + 席位",
        time(17, 0),
        "lhb",
        capability=DataCapability.LHB,
        description="龙虎榜 + 席位 + 派生统计，落 lhb_record / lhb_seat / lhb_*_stat",
        url="https://datacenter-web.eastmoney.com/api/data/v1/get",
        at_min=time(17, 0),
        job_names=("lhb",),
        note=(
            "盘后东财陆续发布，通常 19:20 后才稳定；采集是 17:00–20:00 每 5 分钟"
            "窗口轮询（当天落库即停），20:00 仍没有才算缺失"
        ),
    ),
    _daily(
        "seat-stats",
        "eastmoney",
        "龙虎榜席位统计（派生）",
        time(20, 5),
        "lhb",
        description="按 lhb_seat 近 90 天聚合席位画像，落 lhb_seat_stats / lhb_alias_profile",
        at_min=time(20, 5),
        job_names=("seat-stats",),
        note=(
            "不抓外部接口，派生自当日已落库的 lhb_seat + kline_daily；"
            "排在 20:05，是因为 lhb 窗口轮询到 20:00 才收尾"
        ),
    ),
    EndpointSpec(
        id="quote_snapshot",
        source="eastmoney",
        kind="行情快照（持仓 ∪ 观察池）",
        description="≤200 只 tick + ≤50 只五档，落 quote_tick / quote_book",
        schedule=SCHEDULE_INTERVAL,
        probe="snapshot",
        capability=DataCapability.QUOTE,
        extra_capabilities=(DataCapability.DEPTH,),
        url="https://push2.eastmoney.com/api/qt/ulist.np/get",
        interval_seconds=30.0,
        min_interval_seconds=10.0,
        max_interval_seconds=3_600.0,
        job_names=("quote-snapshot",),
        note="五档只有腾讯（东财不返回五档）；只在连续竞价时段落库，其余时段用例自己跳过",
    ),
    EndpointSpec(
        id="news",
        source="cls",
        kind="资讯（财联社 / 华尔街见闻 / 同花顺）",
        description="三源并发拉最新一页，落 news",
        schedule=SCHEDULE_INTERVAL,
        probe="news",
        capability=DataCapability.NEWS,
        url="https://www.cls.cn/v1/roll/get_roll_list",
        interval_seconds=1_200.0,
        min_interval_seconds=300.0,
        max_interval_seconds=86_400.0,
        job_names=("news-collect",),
        note="财联社不翻页，必须定时落库（铁律 4）；间隔下限 300 秒防限流",
    ),
    EndpointSpec(
        id="market_intraday",
        source="eastmoney",
        kind="盘中情绪快照",
        description="三池当前家数，每 3 分钟一行落 market_intraday",
        schedule=SCHEDULE_INTERVAL,
        probe="pool",
        capability=DataCapability.POOL_SNAPSHOT,
        url="https://push2ex.eastmoney.com/getTopicZTPool",
        interval_seconds=180.0,
        min_interval_seconds=60.0,
        max_interval_seconds=3_600.0,
        job_names=("intraday-snapshot",),
        note="只在连续竞价时段落库，其余时段用例自己跳过（表注释「每 3 分钟一行」）",
    ),
    EndpointSpec(
        id="screen_live",
        source="eastmoney",
        kind="盘中选股扫描（全市场快照）",
        description="20 日箱体突破扫描：clist 全市场分页取快照，命中落 screen_live_hit",
        schedule=SCHEDULE_INTERVAL,
        probe="quotes",
        capability=DataCapability.QUOTE,
        url="https://push2.eastmoney.com/api/qt/clist/get",
        interval_seconds=180.0,
        min_interval_seconds=60.0,
        max_interval_seconds=600.0,
        # 默认开：迁 admin 前是 env `SCREEN_LIVE_ENABLED=True` 硬门（一直真在跑），
        # 收口后默认值必须落在这里，否则去 env 门那一刻选股扫描会被静默关掉（item 498）。
        enabled=True,
        job_names=("screen-live",),
        note="只在连续竞价 09:35 后跑（用例自己跳过）；间隔 60–600 秒，一天约 80 拍",
    ),
    EndpointSpec(
        id="auction_process",
        source="sina",
        kind="竞价过程帧（09:15–09:25）",
        description="逐帧虚拟匹配价/量 + 五档，落 auction_frame（与 09:25 定盘快照 auction_daily 分工）",
        schedule=SCHEDULE_INTERVAL,
        probe="auction_process",
        capability=DataCapability.AUCTION_PROCESS,
        url="https://hq.sinajs.cn/list=",
        interval_seconds=20.0,
        # 下限 10s 对齐调度器 tick（20s）与上游限流：3s 会让一帧（全市场约 45 个请求）
        # 自激堆积，30s 会退化成 40s（docs/collection-schedule.md §五）
        min_interval_seconds=10.0,
        max_interval_seconds=300.0,
        # 默认关：先 shadow 观察一周，管理员在「数据接口」页打开才跑（item 497）
        enabled=False,
        job_names=("auction-process",),
        note=(
            "09:15–09:25 竞价过程逐帧采集，只交易时段（窗口闸门在用例内）；"
            "默认关，在「数据接口」页打开即时生效，不需要改 env / 重启"
        ),
    ),
    EndpointSpec(
        id="pulse",
        source="eastmoney",
        kind="盘中巡检（涨停/炸板/板块异动/止损止盈）",
        description="连续竞价时段每 N 秒扫一遍持仓风控 + 涨停/炸板池 + 板块异动，命中发事件",
        schedule=SCHEDULE_INTERVAL,
        probe="pool",
        capability=DataCapability.QUOTE,
        url="https://push2ex.eastmoney.com/getTopicZTPool",
        interval_seconds=300.0,
        # 一拍要读多个源（持仓风控 / 涨停 / 炸板 / 板块快照），60s 以下会把上游和库
        # 一起打满；1 小时是「只在整点看一眼」的退让上限
        min_interval_seconds=60.0,
        max_interval_seconds=3_600.0,
        # 默认开：迁 admin 前是 env `PULSE_ENABLED=True` 硬门（一直真在跑），
        # 收口后默认值必须落在这里，否则去 env 门那一刻巡检会被静默关掉（item 499）。
        enabled=True,
        job_names=("pulse",),
        note=(
            "只在连续竞价时段真的跑（用例自己跳过）；间隔 60–3600 秒；"
            "在「数据接口」页关掉即时生效，不需要改 env / 重启"
        ),
    ),
    EndpointSpec(
        id="sector_flow_live",
        source="eastmoney",
        kind="板块资金流本地实时（逐只快照）",
        description="盘中每 N 秒抓一次全市场个股资金流 → 逐只落 sector_flow_tick + 板块聚合放内存",
        schedule=SCHEDULE_INTERVAL,
        probe="flows",
        capability=DataCapability.SECTOR_FLOW,
        url="https://push2.eastmoney.com/api/qt/clist/get",
        interval_seconds=120.0,
        # 用例内 `max(interval, 30)` 兜底：全市场约 56 批×100 只，30s 以下请求会自激堆积
        min_interval_seconds=30.0,
        max_interval_seconds=3_600.0,
        # 默认开：迁 admin 前是 env `SECTOR_LIVE_ENABLED=True` 硬门（一直真在跑），
        # 收口后默认值必须落在这里，否则去 env 门那一刻实时资金流会被静默关掉（item 499）。
        enabled=True,
        job_names=("sector-flow-live",),
        note=(
            "只在连续竞价 09:30–11:30 / 13:00–15:00 + 15:00 后一轮收尾（用例自己跳过）；"
            "间隔 30–3600 秒；在「数据接口」页关掉即时生效，不需要改 env / 重启"
        ),
    ),
    EndpointSpec(
        id="quote",
        source="eastmoney",
        kind="实时行情（单只 / 批量）",
        description="读路径：盘后优先读库，盘中 东财 → 腾讯",
        schedule=SCHEDULE_ON_DEMAND,
        probe="quotes",
        capability=DataCapability.QUOTE,
        url="https://push2.eastmoney.com/api/qt/ulist.np/get",
        note="读路径不进调度，enabled 不适用（参数只记录，改超时/重试需重启进程生效）",
    ),
    EndpointSpec(
        id="depth",
        source="tencent",
        kind="五档盘口",
        description="读路径：腾讯批量盘口（东财不返回五档）",
        schedule=SCHEDULE_ON_DEMAND,
        probe="depth",
        capability=DataCapability.DEPTH,
        url="https://qt.gtimg.cn/q=",
        note="暂无备用源：新浪适配器只覆盖指数 K 线，五档降级链只有腾讯（缺口记 roadmap）",
    ),
    EndpointSpec(
        id="kline",
        source="eastmoney",
        kind="K 线（个股 / 指数）",
        description="读路径：盘后读库，盘中 东财 → 腾讯 → 新浪",
        schedule=SCHEDULE_ON_DEMAND,
        probe="kline",
        capability=DataCapability.KLINE_STOCK,
        extra_capabilities=(DataCapability.KLINE_INDEX, DataCapability.KLINE_INDEX_ALL),
        url="https://push2his.eastmoney.com/api/qt/stock/kline/get",
        note="读路径不进调度，enabled 不适用",
    ),
    EndpointSpec(
        id="sina_kline",
        source="sina",
        kind="指数日线（新浪兜底）",
        description="读路径降级：指数日线，覆盖腾讯缺的北证 50",
        schedule=SCHEDULE_ON_DEMAND,
        probe="sina_kline",
        capability=DataCapability.KLINE_INDEX,
        extra_capabilities=(DataCapability.KLINE_INDEX_ALL,),
        url="https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData",
        note="只支持 sh/sz/cyb/kc50/bj50/hs300 六个指数；新浪不返回成交额（缺数据不当 0）",
    ),
    EndpointSpec(
        id="sina_sector",
        source="sina",
        kind="行业板块涨跌榜（新浪兜底）",
        description="读路径降级：东财板块资金流被限流时保底",
        schedule=SCHEDULE_ON_DEMAND,
        probe="sina_sector",
        capability=DataCapability.SECTOR_LIST,
        extra_capabilities=(DataCapability.SECTOR_FLOW,),
        url="https://vip.stock.finance.sina.com.cn/q/view/newSinaHy.php?param=block",
        note="新浪没有主力净流入/涨停家数/概念板块，这些字段由上层落 gap",
    ),
    EndpointSpec(
        id="wscn_news",
        source="wscn",
        kind="资讯（华尔街见闻）",
        description="资讯降级源：由 news-collect 按主源并发拉取，落 news",
        schedule=SCHEDULE_ON_DEMAND,
        probe="wscn",
        capability=DataCapability.NEWS,
        url="https://api-one.wallstcn.com/apiv1/content/lives",
        note="不单独调度：news-collect 按 settings.marketdata_news_sources 并发调用；此处只做连通治理与探活",
    ),
)

_BY_ID = {spec.id: spec for spec in ENDPOINTS}
_BY_JOB = {name: spec for spec in ENDPOINTS for name in spec.job_names}


def endpoint(endpoint_id: str) -> EndpointSpec:
    spec = _BY_ID.get(endpoint_id)
    if spec is None:
        raise NotFound(
            f"未知数据端点：{endpoint_id}",
            detail={"id": endpoint_id, "known": sorted(_BY_ID)},
        )
    return spec


def endpoint_for_job(job_name: str) -> EndpointSpec | None:
    return _BY_JOB.get(job_name)


@dataclass(frozen=True, slots=True)
class ProbeOutcome:
    """一次探活的结果（只做连通 + 格式校验，**不落库**）。"""

    ok: bool
    latency_ms: float
    sample: str | None = None
    error: str | None = None


def _flag(param: str, value: Any, spec: EndpointSpec) -> bool:
    if not isinstance(value, bool):
        raise InvalidArgument(
            f"{param} 必须是布尔值", code="datasource.invalid_param",
            detail={"id": spec.id, "param": param, "value": value},
        )
    return value


def validate_param(spec: EndpointSpec, param: str, value: Any) -> Any:
    """单参数校验 + 归一化（前端可能传字符串/浮点，这里统一成后端口径）。"""
    if param not in spec.editable_params:
        raise InvalidArgument(
            f"{spec.id} 不支持修改 {param}（端点身份不可改；时点仅 daily 端点可配，且受铁律窗口约束）",
            code="datasource.param_not_editable",
            detail={"id": spec.id, "param": param, "editable": list(spec.editable_params)},
        )
    if param == PARAM_ENABLED:
        return _flag(param, value, spec)
    if param == PARAM_TIMEOUT:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidArgument(
                "timeout_ms 必须是整数毫秒",
                code="datasource.invalid_param",
                detail={"id": spec.id, "param": param, "value": value},
            )
        timeout = int(value)
        if not TIMEOUT_MIN_MS <= timeout <= TIMEOUT_MAX_MS:
            raise InvalidArgument(
                f"timeout_ms 应在 {TIMEOUT_MIN_MS}–{TIMEOUT_MAX_MS} 之间",
                code="datasource.invalid_param",
                detail={"id": spec.id, "param": param, "value": value},
            )
        return timeout
    if param == PARAM_RETRIES:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidArgument(
                "max_retries 必须是整数",
                code="datasource.invalid_param",
                detail={"id": spec.id, "param": param, "value": value},
            )
        retries = int(value)
        if not RETRIES_MIN <= retries <= RETRIES_MAX:
            raise InvalidArgument(
                f"max_retries 应在 {RETRIES_MIN}–{RETRIES_MAX} 之间",
                code="datasource.invalid_param",
                detail={"id": spec.id, "param": param, "value": value},
            )
        return retries
    if param == PARAM_INTERVAL:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidArgument(
                "interval_seconds 必须是数字（秒）",
                code="datasource.invalid_param",
                detail={"id": spec.id, "param": param, "value": value},
            )
        return validate_interval(spec, float(value))
    if param == PARAM_AT:
        return validate_at(spec, value)
    raise InvalidArgument(  # 防御：新增参数忘了接分支
        f"未知参数：{param}", code="datasource.invalid_param", detail={"id": spec.id}
    )


def validate_at(spec: EndpointSpec, value: Any) -> str:
    """时点校验：只允许在铁律窗口内调整（`at_min` / `at_max` 是硬门禁）。

    接受 `"HH:MM"` 字符串或 `datetime.time`，归一化成 `"HH:MM"` 落 config。
    提前 = 数据还没最终版（涨停池 15:05 / 龙虎榜 17:00 起窗口轮询 / 竞价 09:25）；
    推后不设上限的端点也不能跨日，前端只让选当天时点。
    """
    if isinstance(value, time):
        moment = value
    elif isinstance(value, str):
        try:
            moment = time.fromisoformat(value.strip())
        except ValueError:
            raise InvalidArgument(
                f"{spec.kind} 的时点应为 HH:MM，收到 {value!r}",
                code="datasource.invalid_param",
                detail={"id": spec.id, "param": PARAM_AT, "value": value},
            ) from None
    else:
        raise InvalidArgument(
            f"{spec.kind} 的时点应为 HH:MM 字符串或 time",
            code="datasource.invalid_param",
            detail={"id": spec.id, "param": PARAM_AT, "value": value},
        )
    moment = moment.replace(tzinfo=None)
    if spec.at_min is not None and moment < spec.at_min:
        raise InvalidArgument(
            f"{spec.kind} 时点不能早于 {_at_text(spec.at_min)}"
            "（铁律：该时点前数据不是最终版或尚未公布）",
            code="datasource.at_below_floor",
            detail={"id": spec.id, "min": _at_text(spec.at_min), "value": _at_text(moment)},
        )
    if spec.at_max is not None and moment > spec.at_max:
        raise InvalidArgument(
            f"{spec.kind} 时点不能晚于 {_at_text(spec.at_max)}",
            code="datasource.at_above_ceiling",
            detail={"id": spec.id, "max": _at_text(spec.at_max), "value": _at_text(moment)},
        )
    return _at_text(moment) or ""


def parse_at(value: Any) -> time | None:
    """config 里的时点值 → `time`；缺失或脏值返回 None（调度器回退注册表默认时点）。"""
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        try:
            return time.fromisoformat(value.strip()).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def validate_interval(spec: EndpointSpec, seconds: float) -> float:
    """频率下调保护：低于源限流下限直接拒绝，给可读原因。"""
    floor = spec.min_interval_seconds
    ceiling = spec.max_interval_seconds
    if floor is None or ceiling is None:
        raise InvalidArgument(
            f"{spec.id} 不是周期采集端点，interval 不可配",
            code="datasource.param_not_editable",
            detail={"id": spec.id},
        )
    if seconds < floor:
        raise InvalidArgument(
            f"{spec.kind} 间隔不能低于 {floor:g} 秒（{SOURCE_LABELS.get(spec.source, spec.source)}"
            f" 的限流下限），当前 {seconds:g} 秒",
            code="datasource.interval_below_floor",
            detail={"id": spec.id, "min": floor, "value": seconds},
        )
    if seconds > ceiling:
        raise InvalidArgument(
            f"{spec.kind} 间隔不能高于 {ceiling:g} 秒",
            code="datasource.interval_above_ceiling",
            detail={"id": spec.id, "max": ceiling, "value": seconds},
        )
    return seconds


def merge_params(
    spec: EndpointSpec, overrides: dict[str, Any]
) -> dict[str, Any]:
    """生效值 = 默认值被 `config` 覆盖（只认可编辑参数，脏覆盖忽略）。"""
    effective = spec.defaults()
    for param in spec.editable_params:
        if param in overrides:
            effective[param] = overrides[param]
    return effective


def overrides_from_entries(
    entries: list[Any], specs: tuple[EndpointSpec, ...] = ENDPOINTS
) -> dict[str, dict[str, Any]]:
    """把 `config` 行（`collection.<id>.<param>`）摊成 {端点id: {param: value}}。"""
    by_prefix = {spec.config_prefix: spec for spec in specs}
    out: dict[str, dict[str, Any]] = {}
    for entry in entries:
        key = getattr(entry, "key", "")
        prefix, _, param = key.rpartition(".")
        spec = by_prefix.get(prefix)
        if spec is None or param not in spec.editable_params:
            continue
        out.setdefault(spec.id, {})[param] = getattr(entry, "value", None)
    return out
