"""数据接口端点注册表（`docs/admin-console.md` §3.5，切片 C 后半）。

**端点清单是代码事实，不落表**：数据源 × 端点（行情 / 五档 / K 线 / 涨停池 / 龙虎榜 …）
由各适配器与 `DataScheduler` 的任务表决定，写进库里只会两边漂移，还要一份迁移。
后台只把**可调参数**（`enabled` / `interval_seconds` / `timeout_ms` / `max_retries` /
`degradation`）读写到 `config` 表的 `collection.<端点id>.*`，走切片 C 同一套配置服务
（乐观锁 + `audit_log`），不另写一套配置读写。

为什么放 `system` 域而不是 `marketdata`：
- 注册表描述的是「平台采集治理」（谁能被调度、多久采、失败降级到谁），与
  `DataScheduler`（system）、配置中心（system）、后台路由（system）同域；
- 放 `marketdata` 会让 system 反向依赖 marketdata 的 application（跨限界上下文），
  或让 marketdata 依赖 system 的配置端口，两种都会打破 §1「依赖单向」；
- 端口本身（东财 / 腾讯 / 新浪 / 同花顺）仍是 marketdata 的事实，这里只引用名字。

口径约束（不可被本页参数破坏，见 `docs/collection-schedule.md` §五）：
- 竞价只在 09:25–09:31 窗口内有效，涨停池 15:05 前不是最终版，龙虎榜 16:00 后才公布，
  财联社不翻页必须定时落库——所以**时点不可配**，本页只能配「采不采 / 间隔 / 超时 / 重试 / 降级」；
- 降级链只允许写入**真实存在的适配器**（如五档只有腾讯：东财明确拒绝返回五档，
  新浪目前只有指数 K 线适配器），不凭空造源。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import time
from typing import Any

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
_DAILY_PARAMS = (PARAM_ENABLED, *_COMMON_PARAMS)
_INTERVAL_PARAMS = (PARAM_ENABLED, PARAM_INTERVAL, *_COMMON_PARAMS)


@dataclass(frozen=True, slots=True)
class EndpointSpec:
    """一个可治理的采集/读取端点。

    `job_names` 是 `DataScheduler` 里真实注册的任务名（手动触发与健康记录都按它对上）；
    读路径端点没有调度任务，`job_names` 为空。
    `degradation_options` 是**真实存在**的备用源，顺序可调，不能新增不存在的适配器。
    `probe` 是 infrastructure 侧探活例程的键（见 `datasource_probe.py`）。
    """

    id: str
    source: str
    kind: str
    description: str
    schedule: str
    probe: str
    at: time | None = None
    interval_seconds: float | None = None
    timeout_ms: int = 15_000
    max_retries: int = 2
    degradation: tuple[str, ...] = ()
    degradation_options: tuple[str, ...] = ()
    job_names: tuple[str, ...] = ()
    min_interval_seconds: float | None = None
    max_interval_seconds: float | None = None
    note: str | None = None

    @property
    def config_prefix(self) -> str:
        return f"{CONFIG_GROUP}.{self.id}"

    @property
    def editable_params(self) -> tuple[str, ...]:
        if self.schedule == SCHEDULE_INTERVAL:
            return _INTERVAL_PARAMS
        if self.schedule == SCHEDULE_DAILY:
            return _DAILY_PARAMS
        return _COMMON_PARAMS

    def config_key(self, param: str) -> str:
        return f"{self.config_prefix}.{param}"

    def defaults(self) -> dict[str, Any]:
        values: dict[str, Any] = {
            PARAM_TIMEOUT: self.timeout_ms,
            PARAM_RETRIES: self.max_retries,
            PARAM_DEGRADATION: list(self.degradation),
        }
        if self.schedule != SCHEDULE_ON_DEMAND:
            values[PARAM_ENABLED] = True
        if self.schedule == SCHEDULE_INTERVAL:
            values[PARAM_INTERVAL] = self.interval_seconds
        return values

    def limits(self) -> dict[str, dict[str, Any]]:
        """可编辑参数的取值范围（前端据此做控件，后端也照它校验）。"""
        limits: dict[str, dict[str, Any]] = {
            PARAM_TIMEOUT: {"min": TIMEOUT_MIN_MS, "max": TIMEOUT_MAX_MS},
            PARAM_RETRIES: {"min": RETRIES_MIN, "max": RETRIES_MAX},
            PARAM_DEGRADATION: {"options": list(self.degradation_options)},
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
        return limits


def _daily(
    id: str,
    source: str,
    kind: str,
    at: time,
    probe: str,
    *,
    description: str,
    job_names: tuple[str, ...] = (),
    degradation_options: tuple[str, ...] = (),
    note: str | None = None,
) -> EndpointSpec:
    return EndpointSpec(
        id=id,
        source=source,
        kind=kind,
        description=description,
        schedule=SCHEDULE_DAILY,
        probe=probe,
        at=at,
        degradation=degradation_options,
        degradation_options=degradation_options,
        job_names=job_names,
        note=note,
    )


# 顺序 = 后台表格顺序 = 交易日时间轴顺序
ENDPOINTS: tuple[EndpointSpec, ...] = (
    _daily(
        "auction",
        "eastmoney",
        "集合竞价快照",
        time(9, 25, 5),
        "auction",
        description="东财 clist 全市场，落 auction_daily",
        job_names=("auction-snapshot",),
        note="只在 09:25–09:31 窗口内有效，时点外触发用例自己跳过（不伪造）",
    ),
    _daily(
        "seal",
        "eastmoney",
        "封单快照",
        time(10, 0),
        "quotes",
        description="池子并集封单额，落 seal_snapshot",
        job_names=("seal:10:00", "seal:11:00", "seal:14:30"),
        note="一天三个时点（10:00 / 11:00 / 14:30），暂停/恢复对整个端点生效",
    ),
    _daily(
        "pools",
        "eastmoney",
        "涨停 / 炸板 / 跌停池",
        time(15, 5),
        "pool",
        description="落 zt_pool / zb_pool / dt_pool",
        job_names=("pools",),
        note="15:05 前不是最终版（铁律 2）",
    ),
    _daily(
        "reasons",
        "ths",
        "涨停原因",
        time(15, 6),
        "reasons",
        description="同花顺涨停原因，落 zt_reason",
        job_names=("reasons",),
    ),
    _daily(
        "emotion",
        "eastmoney",
        "盘面情绪日表",
        time(15, 7),
        "pool",
        description="池子 + 行情算情绪指标，落 emotion_daily",
        job_names=("emotion",),
        note="探活走池子端点（情绪指标由池子与行情派生，没有独立上游）",
    ),
    _daily(
        "minute",
        "eastmoney",
        "5 分钟线",
        time(15, 10),
        "minute",
        description="池子并集的 5 分钟线，落 kline_minute",
        job_names=("minute",),
    ),
    _daily(
        "flows",
        "eastmoney",
        "个股资金流",
        time(15, 20),
        "flows",
        description="池子并集的主子净额，落 stock_flow",
        job_names=("flows",),
    ),
    _daily(
        "themes",
        "eastmoney",
        "题材标签",
        time(15, 21),
        "themes",
        description="个股题材 + 题材榜，落 stock_theme / theme_daily",
        job_names=("themes",),
    ),
    _daily(
        "sector",
        "eastmoney",
        "板块资金流榜",
        time(15, 25),
        "sector_list",
        description="行业/概念板块当日榜，落 sector_daily",
        job_names=("sector",),
    ),
    _daily(
        "index",
        "eastmoney",
        "指数日线",
        time(15, 30),
        "index_kline",
        description="6 条指数增量 upsert，落 index_kline",
        job_names=("index",),
        degradation_options=("tencent", "sina"),
    ),
    _daily(
        "sector_flow",
        "eastmoney",
        "板块资金流历史",
        time(15, 40),
        "sector_flow_history",
        description="逐板块回填资金流日线，落 sector_flow_daily",
        job_names=("sector-flow",),
    ),
    _daily(
        "members",
        "eastmoney",
        "板块成分股",
        time(16, 0),
        "members",
        description="逐板块成分，落 sector_member",
        job_names=("members",),
    ),
    _daily(
        "lhb",
        "eastmoney",
        "龙虎榜 + 席位",
        time(18, 0),
        "lhb",
        description="龙虎榜 + 席位 + 派生统计，落 lhb_record / lhb_seat / lhb_*_stat",
        job_names=("lhb",),
        note="16:00 后才公布（铁律 3）",
    ),
    EndpointSpec(
        id="quote_snapshot",
        source="eastmoney",
        kind="行情快照（持仓 ∪ 观察池）",
        description="≤200 只 tick + ≤50 只五档，落 quote_tick / quote_book",
        schedule=SCHEDULE_INTERVAL,
        probe="snapshot",
        interval_seconds=30.0,
        min_interval_seconds=10.0,
        max_interval_seconds=3_600.0,
        degradation=("tencent",),
        degradation_options=("tencent",),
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
        interval_seconds=1_200.0,
        min_interval_seconds=300.0,
        max_interval_seconds=86_400.0,
        degradation=("wscn", "ths"),
        degradation_options=("wscn", "ths"),
        job_names=("news-collect",),
        note="财联社不翻页，必须定时落库（铁律 4）；间隔下限 300 秒防限流",
    ),
    EndpointSpec(
        id="quote",
        source="eastmoney",
        kind="实时行情（单只 / 批量）",
        description="读路径：盘后优先读库，盘中 东财 → 腾讯",
        schedule=SCHEDULE_ON_DEMAND,
        probe="quotes",
        degradation=("tencent",),
        degradation_options=("tencent",),
        note="读路径不进调度，enabled 不适用（参数只记录，改超时/重试需重启进程生效）",
    ),
    EndpointSpec(
        id="depth",
        source="tencent",
        kind="五档盘口",
        description="读路径：腾讯批量盘口（东财不返回五档）",
        schedule=SCHEDULE_ON_DEMAND,
        probe="depth",
        note="暂无备用源：新浪适配器只覆盖指数 K 线，五档降级链只有腾讯（缺口记 roadmap）",
    ),
    EndpointSpec(
        id="kline",
        source="eastmoney",
        kind="K 线（个股 / 指数）",
        description="读路径：盘后读库，盘中 东财 → 腾讯 → 新浪",
        schedule=SCHEDULE_ON_DEMAND,
        probe="kline",
        degradation=("tencent", "sina"),
        degradation_options=("tencent", "sina"),
        note="读路径不进调度，enabled 不适用",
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
            f"{spec.id} 不支持修改 {param}（端点身份与时点不可配）",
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
    if param == PARAM_DEGRADATION:
        return validate_degradation(spec, value)
    raise InvalidArgument(  # 防御：新增参数忘了接分支
        f"未知参数：{param}", code="datasource.invalid_param", detail={"id": spec.id}
    )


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


def validate_degradation(spec: EndpointSpec, value: Any) -> list[str]:
    """降级链：只能是真实存在的备用源，不能含主源，不重复。"""
    if not isinstance(value, (list, tuple)):
        raise InvalidArgument(
            "degradation 必须是数据源 id 数组",
            code="datasource.invalid_param",
            detail={"id": spec.id, "param": PARAM_DEGRADATION, "value": value},
        )
    options = list(spec.degradation_options)
    chain: list[str] = []
    for item in value:
        source = str(item).strip()
        if source not in options:
            available = "、".join(SOURCE_LABELS.get(o, o) for o in options) or "无"
            raise InvalidArgument(
                f"{spec.kind} 没有可用的降级源 {source!r}（可选：{available}）",
                code="datasource.degradation_not_supported",
                detail={"id": spec.id, "source": source, "options": options},
            )
        if source in chain:
            raise InvalidArgument(
                f"降级链重复：{source}",
                code="datasource.invalid_param",
                detail={"id": spec.id, "param": PARAM_DEGRADATION, "value": value},
            )
        chain.append(source)
    return chain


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
