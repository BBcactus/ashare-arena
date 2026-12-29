"""数据健康看板：表新鲜度 / 完整性 / 孤儿引用。

后台只读体检，回答一个问题：**哪张表的数据不新鲜、不完整、是脏的、有孤儿**。
写操作不在这里——清理是另一件事，看板只诊断不下手。

口径（详见 `docs/admin-console.md` 数据健康一节）：
- **新鲜度**：表的业务日期列 `MAX(date)` 与最近交易日比，落后按**交易日**算（不是自然日）；
- **脏数据**：`trade_date` 表的最新日期不是交易日（如周六写进 `zt_pool`）；
- **完整性**：有明确基线的表，最新交易日行数低于基线的 85%；
- **孤儿**：跨表引用断裂，全部用 `NOT EXISTS`（`LEFT JOIN ... IS NULL` 在有重复行时会算错）。

`ingested_at` 表只判新鲜度，**不判脏**：入库时间落在周末是正常的（新闻、
证券名录没有"交易日"概念），拿工作日去否定它只会制造噪声。
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from app.shared.kernel.lhb import INVESTOR_CATEGORY_SEAT_CODES
from app.shared.kernel.task_run import RUN_OK, RUN_RUNNING
from app.shared.kernel.time import CN_TZ, to_beijing_iso

# 只读看板复用配置中心的读权限点。任务描述里的 `system:config:read` 并未在迁移中
# 种子（见 `alembic/versions/20261120_b7c1d2e3f4a5_admin_auth.py` 的 OPERATOR/ANALYST
# 权限集合），而本片要求"不加迁移"；`config:param:read` 语义即"读配置"，
# operator / analyst 都已持有，不会把只读看板挡在门外。
READ_PERMISSION = "config:param:read"

DataHealthStatus = Literal["ok", "stale", "empty", "dirty", "incomplete", "waiting"]
HealthSeverity = Literal["ok", "warn", "fail"]

#: 最新交易日行数低于基线的这个比例即判不完整。取 85% 而不是 80%：
#: 实测 `sector_daily` 11-20 为 996/1205 = 82.7%，80% 会漏掉。
INCOMPLETE_THRESHOLD = 0.85

#: 完整性只看有明确预期的表；`zt/zb/dt` 池随行情变化，没有固定行数。
REFERENCE_BASELINE_TABLES: Mapping[str, str] = {
    "kline_daily": "securities",
    "index_kline": "index_meta",
}
#: 没有外部基准、用自己最近 5 个交易日行数中位数做基线的表。
MEDIAN_BASELINE_TABLES = frozenset({"sector_daily"})
#: 取多少个交易日算中位数（不含被检查的那一天）。
BASELINE_WINDOW = 5

# ------------------------------------------------------------ 当日 vs 前一交易日腰斩
# 为什么要单独一条：上面的「完整性」只看最新交易日相对基线，最新交易日**整天缺行**
# 时表状态是 `stale`（warn），既不发通知也不显眼。2026-12-03 全市场 `kline_daily`
# 缺 0 行（11-30 / 12-01 / 12-02 都齐）就是这样悄悄发生的：日终采集没入库，第二天
# 才发现，事故复盘时无法确认当时库里的行情停在哪天。这里按「当日条数 vs 前一交易日」
# 判 fail，16:30 守卫直接通知 owner/管理员。
#: 当日条数低于前一交易日的这个比例即判腰斩；后台可调（`Settings.kline_daily_drop_ratio`）。
DAY_DROP_RATIO = 0.9
#: 早于这个时点，当天的日线本来就还没采（`kline-daily` 15:10 跑），不判腰斩。
DAY_DROP_AFTER = time(16, 0)

STATUS_SEVERITY: Mapping[DataHealthStatus, HealthSeverity] = {
    "ok": "ok",
    "stale": "warn",
    "incomplete": "warn",
    "empty": "fail",
    "dirty": "fail",
    # 上游今天还没到发布时点（如龙虎榜 18:00）。不是异常，但也不是「已就绪」，
    # 单独一个状态让看板说明「18:00 后才有」。
    "waiting": "ok",
}

# ---------------------------------------------------------------- 时点任务到点检查
# 为什么单列一类：`mandate-baseline`（09:20）与 `auction-snapshot`（09:25）都是
# **一次性时点任务**。表新鲜度看不出「今天到点了但任务没跑」——`auction_daily`
# 落后一天和「09:25 窗口外被跳过」在表里长得一样；`mandate-baseline` 全账户
# skipped 时表里也没有新行。它们的交易日判断也不能靠当日日线（今天这根收盘后才有），
# 走离线休市表 `is_trading_day`。所以看板直接查 `task_run` 的今日执行记录，
# 交易日到点还没有 ok 记录就报 fail。

ScheduleStatus = Literal["ok", "pending", "running", "missing", "failed", "empty", "skipped"]

SCHEDULE_STATUS_SEVERITY: Mapping[ScheduleStatus, HealthSeverity] = {
    "ok": "ok",
    "pending": "ok",  # 还没到点，不是问题
    "skipped": "ok",  # 非交易日，不检查
    "running": "warn",
    "missing": "fail",
    "failed": "fail",
    "empty": "fail",
}


@dataclass(frozen=True, slots=True)
class ScheduleCheckSpec:
    """一个必须按时产出的定时任务。

    `table` 非空时，除了任务成功还要求该表当天有行（如 `auction_daily`）——
    任务「跑成功但 0 行」等于没产出。
    """

    task_name: str
    due_at: time
    description: str
    table: str | None = None


#: 到点必须产出的任务。新增时点任务时同步补这里，`tests/test_admin_data_health.py`
#: 的交易日用例会一起覆盖。
SCHEDULE_CHECKS: tuple[ScheduleCheckSpec, ...] = (
    ScheduleCheckSpec(
        task_name="mandate-baseline",
        due_at=time(9, 20),
        description="09:20 记录当日基准权益（mandate 单日亏损的基准）",
    ),
    ScheduleCheckSpec(
        task_name="auction-snapshot",
        due_at=time(9, 25, 5),
        description="09:25 定开盘价后采集集合竞价快照",
        table="auction_daily",
    ),
    # 两融是 T+1 发布、日更任务默认取最近 5 个交易日：窗口内漏采下一轮能自愈，但任务没跑/
    # 跑失败仍必须在**当天**就看见（否则可能一路拖出窗口）。16:25 是任务自身的截止时点，
    # 排在 16:30 守卫之前；「跑成功但返回 gap」由 source_gaps 那条路径兜住。
    ScheduleCheckSpec(
        task_name="margin",
        due_at=time(16, 25),
        description="16:25 采集两融最近 5 个交易日（T+1 发布；5 是默认窗口，可加大/翻页回补）",
    ),
)


@dataclass(frozen=True, slots=True)
class TaskRunSnapshot:
    """`task_run` 今日执行记录（只取判定需要的列）。"""

    task_name: str
    status: str
    started_at: datetime
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ScheduleCheck:
    """一个时点任务的到点检查结果。"""

    task_name: str
    due_at: time
    description: str
    status: ScheduleStatus
    last_started_at: datetime | None
    last_status: str | None
    rows: int | None
    message: str

    @property
    def severity(self) -> HealthSeverity:
        return SCHEDULE_STATUS_SEVERITY[self.status]

    def to_payload(self) -> dict[str, Any]:
        return {
            "task_name": self.task_name,
            "due_at": self.due_at.strftime("%H:%M"),
            "description": self.description,
            "status": self.status,
            "severity": self.severity,
            "last_started_at": (
                None if self.last_started_at is None else to_beijing_iso(self.last_started_at)
            ),
            "last_status": self.last_status,
            "rows": self.rows,
            "message": self.message,
        }


def evaluate_schedule(
    spec: ScheduleCheckSpec,
    *,
    now: datetime,
    is_trading_day: bool,
    runs: Sequence[TaskRunSnapshot],
    rows: int | None = None,
    enabled: bool = True,
) -> ScheduleCheck:
    """判定一个时点任务到点后是否已产出。

    优先级：非交易日 > 已停用 > 未到点 > 成功（且表有行）> 运行中 > 失败/缺失。
    一天里只要有一次成功的执行就算 ok（手动补跑、重启补跑都算），
    不要求一定是 `due_at` 之后那次。

    `enabled=False`（后台把端点关掉）时返回 `skipped` 而不是 missing：任务停用是
    管理员的显式选择，不能每天误报一次「到点仍未执行」。
    """
    moment = now.astimezone(CN_TZ)
    latest = max(runs, key=lambda run: run.started_at, default=None)
    last_started = None if latest is None else latest.started_at
    last_status = None if latest is None else latest.status

    def _check(status: ScheduleStatus, message: str) -> ScheduleCheck:
        return ScheduleCheck(
            task_name=spec.task_name,
            due_at=spec.due_at,
            description=spec.description,
            status=status,
            last_started_at=last_started,
            last_status=last_status,
            rows=rows,
            message=message,
        )

    if not is_trading_day:
        return _check("skipped", f"{spec.task_name} 非交易日，不检查")
    if not enabled:
        return _check("skipped", f"{spec.task_name} 已在后台停用，不检查")
    if moment.timetz().replace(tzinfo=None) < spec.due_at:
        return _check("pending", f"{spec.task_name} 还没到 {spec.due_at:%H:%M}")

    ok_run = next((run for run in runs if run.status == RUN_OK), None)
    if ok_run is not None:
        if spec.table is not None and not rows:
            return _check(
                "empty",
                f"{spec.task_name} 今日执行成功，但 {spec.table} 当天 0 行"
                f"（{spec.description}）",
            )
        return _check(
            "ok",
            f"{spec.task_name} 今日已成功执行（{ok_run.started_at.astimezone(CN_TZ):%H:%M:%S}）",
        )
    if any(run.status == RUN_RUNNING for run in runs):
        return _check(
            "running",
            f"{spec.task_name} 正在运行（{moment:%H:%M} 已过 {spec.due_at:%H:%M} 仍未收尾）",
        )
    if latest is not None:
        return _check(
            "failed",
            f"{spec.task_name} 今日执行失败：{latest.error or '未知错误'}",
        )
    return _check(
        "missing",
        f"{spec.task_name} 到 {spec.due_at:%H:%M} 仍未执行（{spec.description}）",
    )


def schedule_anomalies(checks: Sequence[ScheduleCheck]) -> tuple[Anomaly, ...]:
    """时点检查里只把 warn/fail 翻成人话（ok/pending/skipped 不刷屏）。"""
    return tuple(
        Anomaly(severity=check.severity, message=check.message, repair=SCHEDULE_REPAIR)
        for check in checks
        if check.severity != "ok"
    )

#: 五条孤儿检查，顺序即展示顺序。
ORPHAN_CHECKS: tuple[str, ...] = (
    "principal",
    "capital_account",
    "user_capital",
    "wake_policy",
    "oms_position",
)

ORPHAN_SEVERITY: Mapping[str, HealthSeverity] = {
    "principal": "warn",  # 多为历史注册残留，不影响在跑的账户
    "capital_account": "fail",  # 账务数据挂在不存在的 principal 上
    "user_capital": "fail",
    "wake_policy": "warn",
    "oms_position": "fail",
}

#: 孤儿账户明细最多列几条；其余折成一行汇总。
ORPHAN_DETAIL_LIMIT = 20


@dataclass(frozen=True, slots=True)
class TableSpec:
    """一张表的健康检查定义：表名 + 用来判新鲜度的日期列。

    `allowed_lag_days` 是「发布节奏本身造成的合理滞后」：只在**声明过**的表上放宽 stale 判定，
    免得两融这类 T+1 发布的数据每天都被标成「今天该有但没有」。诊断结果里的 `lag_days`
    仍然如实显示真实滞后，只有状态判定用放宽后的值。

    `publish_after` 是「当天的数据最早几点才可能有」：只对**当天**生效。今天还没到点时
    缺当日数据不是异常（状态 `waiting`），过了时点或到了次日仍缺就照旧算 stale/异常。
    以后哪张表要加发布时点，就在下面 `_LHB_*` 那种写法里给 `TableSpec` 补这个字段，
    不要在看板逻辑里按表名特判。
    """

    table: str
    date_column: str
    allowed_lag_days: int = 0
    publish_after: time | None = None


#: 龙虎榜的发布时点：东财盘后**陆续**发布，通常 19:20 左右才稳定（2026-11-24 实测
#: 19:22 落库），所以采集窗口一直轮询到 20:00——20:00 仍没有才按缺失算。
#: 只影响「当天」——次日还没补上必须继续红。
LHB_PUBLISH_AFTER = time(20, 0)
LHB_TABLES = frozenset({"lhb_record", "lhb_stock_stat"})

# LHB 的评分侧下游 `candidate-rescore`（20:30，见 `app/main.py`）会在榜单落库后覆盖重算
# `candidates`：同一天两次写库只改 `ingested_at`、不改 `trade_date`，所以 `candidates` 的
# spec 保持「按交易日判新鲜度、无发布时点门槛」，15:35~20:30 之间不会因这次重写误报。
# 若有人把它改成 `ingested_at` 口径或加 `publish_after`，
# `tests/test_analysis_lhb_scoring.py::test_candidates_health_spec_stays_date_based` 会红。


def _trade_date_spec(name: str) -> TableSpec:
    return TableSpec(
        table=name,
        date_column="trade_date",
        publish_after=LHB_PUBLISH_AFTER if name in LHB_TABLES else None,
    )


#: 有 `trade_date` 的 20 张表（`margin_trade_daily` 上游 T+1 发布，容一天滞后）。
TRADE_DATE_TABLES: tuple[TableSpec, ...] = tuple(
    _trade_date_spec(name)
    for name in (
        "kline_daily",
        "index_kline",
        "zt_pool",
        "zb_pool",
        "dt_pool",
        "emotion_daily",
        "sector_daily",
        "sector_flow_daily",
        "theme_daily",
        "lhb_record",
        "lhb_stock_stat",
        "auction_daily",
        "seal_snapshot",
        "market_intraday",
        "pool_flow",
        "zt_reason",
        "stock_flow",
        "candidates",
    )
) + (
    TableSpec(table="margin_trade_daily", date_column="trade_date", allowed_lag_days=1),
    # 估值 15:18 才采：15:20 之前缺当日数据是正常的（同龙虎榜发布时点口径），
    # 过了 15:20 或次日仍缺才落 stale；覆盖率 <95% 由采集器写 market_data_gap。
    TableSpec(table="fact_valuation", date_column="trade_date", publish_after=time(15, 20)),
)

#: 只有入库时间、没有业务日期的 5 张表。
#:
#: `sector_member` / `securities` 是静态数据，调度改成「每周成功一次，本周未成功时补跑」
#: （见 `system/application/scheduler.py` 的 `Job.weekly`）。新鲜度判定相应放宽到 10 个
#: 交易日：周更任务成功后本周不再写，「一致到上一次成功」本身就跨 5 个交易日（含当天）；
#: 再留 5 个交易日余量给周内重试 / 节假日调休，超过 10 个交易日仍没刷新才报 stale。
#: `news` / `sector_meta` 仍是日更，维持默认 0。
#:
#: `dim_stock_status_history` 是事件表（ST/名称变化才新增区间）：写入侧每天刷新开放区间的
#: `observed_at/ingested_at` 作为心跳，所以按 10 个交易日判「任务是不是停了」；历史区间本身
#: 不按日期判脏。没有上游可重拉，修复入口只有人工 CSV（`scripts/backfill_st_history.py`）。
INGESTED_AT_TABLES: tuple[TableSpec, ...] = (
    TableSpec(table="news", date_column="ingested_at"),
    TableSpec(table="sector_member", date_column="ingested_at", allowed_lag_days=10),
    TableSpec(table="sector_meta", date_column="ingested_at"),
    TableSpec(table="securities", date_column="ingested_at", allowed_lag_days=10),
    TableSpec(
        table="dim_stock_status_history", date_column="ingested_at", allowed_lag_days=10
    ),
)

#: 业务日期不是 `trade_date` 的表：外盘日线按**美股当地交易日** `us_date` 落库，
#: A 股交易日 09:00 前最新一根就是上一美股交易日，故同样容一天滞后。
US_DATE_TABLES: tuple[TableSpec, ...] = (
    TableSpec(table="overseas_kline", date_column="us_date", allowed_lag_days=1),
)

TABLE_SPECS: tuple[TableSpec, ...] = (
    TRADE_DATE_TABLES + INGESTED_AT_TABLES + US_DATE_TABLES
)

#: 表名 → 中文说明，给数据健康看板的人读列用（与 `docs/data-model.md` 的标题对齐）。
#: 表名本身是库内标识、不能翻译；说明只做展示，不参与任何判定。
#: 新增表时这里必须补一条：`tests/test_data_health_repair.py` 会钉住覆盖率。
TABLE_LABELS: dict[str, str] = {
    "kline_daily": "个股日线",
    "index_kline": "指数日线",
    "zt_pool": "涨停池",
    "zb_pool": "炸板池",
    "dt_pool": "跌停池",
    "emotion_daily": "每日情绪指标",
    "sector_daily": "板块水位",
    "sector_flow_daily": "板块资金流日线",
    "theme_daily": "每日题材榜",
    "lhb_record": "龙虎榜明细",
    "lhb_stock_stat": "龙虎榜个股统计",
    "auction_daily": "集合竞价",
    "seal_snapshot": "封单快照",
    "market_intraday": "日内情绪快照",
    "pool_flow": "板块资金流（涨停池口径）",
    "zt_reason": "涨停原因",
    "stock_flow": "个股资金流",
    "candidates": "龙头候选池",
    "margin_trade_daily": "两融余额日频",
    "fact_valuation": "日频估值",
    "news": "资讯",
    "sector_member": "板块成分股",
    "sector_meta": "板块元数据",
    "securities": "证券主数据",
    "dim_stock_status_history": "历史 ST 状态",
    "overseas_kline": "海外指数日线",
}


# ---------------------------------------------------------------- 可修性判定
# 看板不只诊断，还要回答「这张表怎么补、补不了为什么」（图 71 的闭环）。
# `REPAIR_BY_TABLE` 与 `UNREPAIRABLE_REASON` **覆盖 `TABLE_SPECS` 全部表且互斥**：
# 能修的表不在后者里，不能修的表必须在前者里缺席并给出人话原因。
# 新增表时两条映射必须同步补，否则 `tests/test_data_health_repair.py` 会挂。

RepairKind = Literal["sync", "kline", "recompute", "manual", "none"]

#: `MAX_REPAIR_DAYS` 之外更早的缺口只提示「需人工处理」，不自动跑。
MAX_REPAIR_DAYS = 10


@dataclass(frozen=True, slots=True)
class RepairSpec:
    """一张表的自动修复方式。

    - `kind="sync"`：走 `app.marketdata.application.sync_runner.run_sync`，`what` 是其 `--what` 名；
    - `kind="kline"`：走 `CollectDailyKline` 回补个股日线（只补缺，不覆盖已有行）；
    - `kind="recompute"`：不是采集，按 `emotion_daily` 重算派生表；
    - `kind="manual"` / `kind="none"`：不可自动修，原因写在 `UNREPAIRABLE_REASON`。
    """

    kind: RepairKind
    #: 传导给采集入口的 `--what`；recompute / manual / none 为空串。
    what: str
    #: 该 what 是否支持指定日期（不支持就只能整体重刷）。
    supports_date: bool
    #: 面向管理员的一句话说明（中文，说清「点了会发生什么」）。
    description: str


#: 能自动修的表 → 修复方式。覆盖率由单测钉住。
REPAIR_BY_TABLE: Mapping[str, RepairSpec] = {
    # A. sync 可回补：支持指定交易日
    "zt_pool": RepairSpec(
        kind="sync",
        what="pools",
        supports_date=True,
        description="从东方财富重新采集涨停池（可指定交易日）。",
    ),
    "zb_pool": RepairSpec(
        kind="sync",
        what="pools",
        supports_date=True,
        description="从东方财富重新采集炸板池（可指定交易日）。",
    ),
    "dt_pool": RepairSpec(
        kind="sync",
        what="pools",
        supports_date=True,
        description="从东方财富重新采集跌停池（可指定交易日）。",
    ),
    "zt_reason": RepairSpec(
        kind="sync",
        what="reasons",
        supports_date=True,
        description="从同花顺重新采集涨停原因（可指定交易日）。",
    ),
    "lhb_record": RepairSpec(
        kind="sync",
        what="lhb",
        supports_date=True,
        description="从东方财富重新采集龙虎榜明细（可指定交易日；盘后当晚陆续发布，通常 19:20 后才稳定）。",
    ),
    "lhb_stock_stat": RepairSpec(
        kind="sync",
        what="lhb",
        supports_date=True,
        description="从东方财富重新采集龙虎榜个股统计（可指定交易日）。",
    ),
    "emotion_daily": RepairSpec(
        kind="sync",
        what="emotion",
        supports_date=True,
        description="从东方财富重新计算盘面情绪日表（可指定交易日）。",
    ),
    "sector_daily": RepairSpec(
        kind="sync",
        what="sector",
        supports_date=True,
        description="从东方财富重新采集板块资金流日表（可指定交易日）。",
    ),
    "sector_meta": RepairSpec(
        kind="sync",
        what="sector",
        supports_date=True,
        description="随板块日表采集刷新板块名称与拼音索引（可指定交易日）。",
    ),
    "stock_flow": RepairSpec(
        kind="sync",
        what="flows",
        supports_date=True,
        description="从东方财富重新采集个股资金流（按当日涨停池并集逐只取，可指定交易日）。",
    ),
    "theme_daily": RepairSpec(
        kind="sync",
        what="themes",
        supports_date=True,
        description="从东方财富重新采集题材标签与题材榜（按当日涨停池并集逐只取，可指定交易日）。",
    ),
    "seal_snapshot": RepairSpec(
        kind="sync",
        what="seal",
        supports_date=True,
        description="从腾讯/新浪重新采集封单快照（可指定交易日）。",
    ),
    # B. sync 只能整体重刷
    "index_kline": RepairSpec(
        kind="sync",
        what="index",
        supports_date=False,
        description="按指数全历史重取日线（一次性重刷，不支持只补某一天）。",
    ),
    "sector_flow_daily": RepairSpec(
        kind="sync",
        what="sector-flow",
        supports_date=False,
        description="按板块全历史重刷板块资金流（一次性重刷，不支持只补某一天）。",
    ),
    "pool_flow": RepairSpec(
        kind="sync",
        what="pool-flow",
        supports_date=True,
        description=(
            "按同一交易日已落库的池子/板块成分/板块与个股主力净额重算池内资金流"
            "（16:15 的日更任务同一个用例；需先补齐这四张表的当日数据）。"
        ),
    ),
    "overseas_kline": RepairSpec(
        kind="sync",
        what="overseas",
        supports_date=False,
        description="重拉 10 条外盘指数近 520 根日线（按 (secid, us_date) 幂等，不会重复插入）。",
    ),
    "sector_member": RepairSpec(
        kind="sync",
        what="members",
        supports_date=False,
        description="刷新板块成分股当前快照（成分是当前状态，补不了历史）。",
    ),
    # C. 个股日线：本项目自己向东财回补（只补缺，不覆盖已有行）
    "kline_daily": RepairSpec(
        kind="kline",
        what="kline",
        supports_date=True,
        description=(
            "按代码逐只回补个股日线（只补缺，不覆盖已有行；"
            "全市场初次回补建议用 scripts/bootstrap_history.py）。"
        ),
    ),
    # E. 重算
    "candidates": RepairSpec(
        kind="recompute",
        what="",
        supports_date=True,
        description="按当日 emotion_daily 重新计算龙头候选池（重算，不是采集）。",
    ),
}


#: 不能自动修的表 → 中文原因（给人看，说清为什么补不了）。
#:
#: `auction_daily` / `margin_trade_daily` / `market_intraday` / `news` 是时点快照：
#: 上游只在当时提供，事后拿不到历史，本项目也不伪造这些行。
UNREPAIRABLE_REASON: Mapping[str, str] = {
    "securities": (
        "证券主数据没有采集入口（现有 --what 都不写 securities），"
        "需要人工导入或初始化，无法自动回补。"
    ),
    "auction_daily": (
        "集合竞价快照只在 9:25 那一瞬有效，上游不提供历史；"
        "历史数据需回补，见 docs/data-bootstrap.md。"
    ),
    "margin_trade_daily": (
        "日更任务默认只写最近 5 个交易日（T+1 发布），窗口内缺口下一轮自愈；"
        "更早的历史现有调度入口不翻页，需手动用 `SyncMarginTrade(days=…)` 或按 pageNumber 翻页回补，"
        "见 docs/data-bootstrap.md。"
    ),
    "market_intraday": (
        "盘中情绪脉冲只在当时提供，上游不提供历史；"
        "日更已接入（连续竞价每 3 分钟，intraday-snapshot），历史数据需回补，见 docs/data-bootstrap.md。"
    ),
    "fact_valuation": (
        "估值（PE/PB/量比/市值）来自东财 ulist 的当日快照，上游不提供历史值；"
        "当日漏采可手动跑 `python -m scripts.backfill_valuation --date <今天>` 重采，"
        "更早只能从 raw 快照回放（若当天采集已落盘），见 docs/data-bootstrap.md。"
    ),
    "news": (
        "资讯上游只提供最新一页，历史缺口无法自动回补；"
        "历史数据需回补，见 docs/data-bootstrap.md。"
    ),
    "dim_stock_status_history": (
        "历史 ST 区间没有完整回溯源：只能从上线日起每日观测，早期区间靠人工从公告/"
        "交易所名录补录（`scripts/backfill_st_history.py --file <csv>`，source='manual'）。"
        "任务停止只会缺观测日后的变更，不会让既有区间失真。"
    ),
}


@dataclass(frozen=True, slots=True)
class TableStat:
    """仓储一次 UNION ALL 查回来的原始统计。"""

    table: str
    rows: int
    latest: date | None


@dataclass(frozen=True, slots=True)
class OrphanAccountRef:
    """`capital_account` 里 principal 不存在的账户（异常描述要用到 id 和现金）。"""

    id: UUID
    principal_id: UUID | None
    cash: Decimal | None


@dataclass(frozen=True, slots=True)
class AccountArchiveFacts:
    """归档一个 `capital_account` 前要先看清的事实，全是只读快照。"""

    id: UUID
    principal_id: UUID | None
    name: str
    cash: Decimal | None
    frozen_cash: Decimal | None
    archived_at: datetime | None
    #: principal 是否还活着。活着说明这不是孤儿账户，归档会误伤真账户。
    principal_exists: bool
    open_positions: tuple[tuple[str, Decimal | None], ...] = ()
    #: 当前该系统里未归档的账户数，用来展示「归档后有效账户数」。
    active_accounts: int = 0


@dataclass(frozen=True, slots=True)
class AccountArchivePlan:
    """归档预览 + 能不能归档。`allowed=False` 时 `refusal` 说清为什么。"""

    allowed: bool
    preview: dict[str, Any]
    refusal: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "refusal": self.refusal,
            "preview": self.preview,
        }


def plan_orphan_archive(facts: AccountArchiveFacts) -> AccountArchivePlan:
    """孤儿账户归档的守卫：只归档、不删行，且不能归档一个还在交易的账户。

    守卫顺序（先拦硬的）：已归档 → 不是孤儿（principal 还在）→ 有未平仓持仓 →
    有冻结资金。前两条是「别误伤」，后两条是「别归档一个还在用的账户」。
    """
    frozen = Decimal(facts.frozen_cash or 0)
    preview: dict[str, Any] = {
        "account_id": facts.id,
        "principal_id": facts.principal_id,
        "name": facts.name,
        "cash": _money(facts.cash),
        "frozen_cash": _money(frozen),
        "open_positions": [
            {"code": code, "qty_total": None if qty is None else str(qty)}
            for code, qty in facts.open_positions
        ],
        "would_archive_rows": 0 if facts.archived_at is not None else 1,
        # 只写 archived_at，不 DELETE 任何行；列出来是给二次确认看。
        "deletes_rows": False,
        "active_accounts_before": facts.active_accounts,
        "active_accounts_after": (
            facts.active_accounts
            if facts.archived_at is not None
            else max(facts.active_accounts - 1, 0)
        ),
    }

    def refuse(reason: str) -> AccountArchivePlan:
        return AccountArchivePlan(allowed=False, preview=preview, refusal=reason)

    if facts.archived_at is not None:
        return refuse(
            f"该账户已在 {to_beijing_iso(facts.archived_at)} 归档，无需重复操作"
        )
    if facts.principal_exists:
        return refuse(
            f"principal #{facts.principal_id} 仍存在，这不是孤儿账户；"
            "归档会误伤真实账户，请改用正常的账户停用流程"
        )
    if facts.open_positions:
        codes = "、".join(code for code, _ in facts.open_positions[:5])
        return refuse(
            f"该账户还有 {len(facts.open_positions)} 个未平仓持仓（{codes}），"
            "先清仓再归档"
        )
    if frozen != 0:
        return refuse(
            f"该账户还有 {_money(frozen)} 元冻结资金（挂单/待结算），"
            "先撤单或结算再归档"
        )
    return AccountArchivePlan(allowed=True, preview=preview)


@dataclass(frozen=True, slots=True)
class TableFreshness:
    table: str
    date_column: str
    rows: int
    latest: date | None
    expected: date | None  # 最近交易日
    lag_days: int | None  # 交易日差（不是自然日）
    status: DataHealthStatus
    #: 当日发布时点（`HH:MM`）；只有声明过时点的表才有。前端用它解释 `waiting`。
    publish_after: time | None = None

    def to_payload(self) -> dict[str, Any]:
        repair = REPAIR_BY_TABLE.get(self.table)
        return {
            "table": self.table,
            "label": TABLE_LABELS.get(self.table),
            "date_column": self.date_column,
            "rows": self.rows,
            "latest": _iso(self.latest),
            "expected": _iso(self.expected),
            "lag_days": self.lag_days,
            "status": self.status,
            "publish_after": (
                None
                if self.publish_after is None
                else self.publish_after.strftime("%H:%M")
            ),
            # 能修给修复方式，不能修给原因；两者互斥且必有一个非空（单测钉住）。
            "repair": (
                None
                if repair is None
                else {
                    "kind": repair.kind,
                    "what": repair.what,
                    "supports_date": repair.supports_date,
                    "description": repair.description,
                }
            ),
            "unrepairable_reason": (
                None if repair is not None else UNREPAIRABLE_REASON.get(self.table)
            ),
        }


RepairMode = Literal["auto", "manual", "none"]


@dataclass(frozen=True, slots=True)
class RepairAdvice:
    """一条异常能不能自动修。

    三分类是给管理员看的（`docs/admin-console.md`「异常分三类」）：
    - `auto`：点一下就补，`action` 说会跑什么；
    - `manual`：有明确的人工动作，但需要人确认（归档账户、重跑时点任务）；
    - `none`：只能知道，上游不提供历史/没有入口，`action` 说明去哪儿看。
    """

    mode: RepairMode
    action: str
    #: `manual` / `none` 为什么不能自动做；`auto` 为 None。
    reason: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {"mode": self.mode, "action": self.action, "reason": self.reason}


@dataclass(frozen=True, slots=True)
class Anomaly:
    """一条人话异常。severity 跟着每一行走，前端才能逐条标红/标黄。"""

    severity: HealthSeverity
    message: str
    #: 默认按「只能知道」处理：新增异常来源时不给修复建议也不会谎称可修。
    repair: RepairAdvice = RepairAdvice(
        mode="none", action="没有可用的修复入口", reason="该异常还没有配修复方式"
    )
    #: 表级异常带上表名，「修复全部」据此挑选可自动修的表。
    table: str | None = None
    #: 可定位到具体对象时给出来（如 `capital_account` 的 id），前端才能挂受控动作。
    subject_type: str | None = None
    subject_id: UUID | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "message": self.message,
            "repair": self.repair.to_payload(),
            "table": self.table,
            "subject": (
                None
                if self.subject_type is None or self.subject_id is None
                else {"type": self.subject_type, "id": str(self.subject_id)}
            ),
        }


@dataclass(frozen=True, slots=True)
class SectorFlowReconSnapshot:
    """一天的板块资金对拍汇总（`sector_flow_recon` 一行，storage 在 marketdata 域）。"""

    trade_date: date
    kind: str
    compared: int
    mismatched: int
    max_rel_diff: float | None = None
    as_of: datetime | None = None


def sector_flow_recon_anomalies(
    rows: Sequence[SectorFlowReconSnapshot],
) -> tuple[Anomaly, ...]:
    """把对拍结果翻成异常条目：有偏差 → warn；某天本地值与上游完全对不上 → fail。

    data_health 是在线算出来的，没有「健康记录表」；这里只读对拍留档，不写任何东西。
    没有留档（刚上线 / 非交易日）时安静地不报，别把「还没开始对拍」当异常。
    """
    anomalies: list[Anomaly] = []
    for row in rows:
        if not row.compared:
            continue
        if row.mismatched == row.compared:
            anomalies.append(
                Anomaly(
                    severity="fail",
                    message=(
                        f"板块资金对拍 {row.trade_date} {row.kind}：{row.compared} 个可比板块"
                        "全部对不上上游，本地 Σ成分股口径疑似失效（成分表过期或资金流没采全），"
                        "读路径已回退上游值"
                    ),
                    repair=SECTOR_FLOW_REPAIR,
                )
            )
            continue
        if row.mismatched:
            worst = "" if row.max_rel_diff is None else f"，最大相对偏差 {row.max_rel_diff:.2%}"
            anomalies.append(
                Anomaly(
                    severity="warn",
                    message=(
                        f"板块资金对拍 {row.trade_date} {row.kind}：{row.mismatched}/{row.compared} "
                        f"个板块本地值与上游差 >5% 或符号相反{worst}（详见 sector_flow_recon.details，"
                        "动态板块与 sw1/sw2 已按设计排除）"
                    ),
                    repair=SECTOR_FLOW_REPAIR,
                )
            )
    return tuple(anomalies)


@dataclass(frozen=True, slots=True)
class SourceGap:
    """一条未解决的采集缺口（`market_data_gap` 一行，storage 在 marketdata 域）。"""

    trade_date: date
    data_point: str
    code: str
    source: str
    error_type: str
    attempts: int
    first_seen_at: datetime
    last_seen_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "trade_date": self.trade_date.isoformat(),
            "data_point": self.data_point,
            "code": self.code,
            "source": self.source,
            "error_type": self.error_type,
            "attempts": self.attempts,
            "first_seen_at": to_beijing_iso(self.first_seen_at),
            "last_seen_at": to_beijing_iso(self.last_seen_at),
        }


def source_gap_anomalies(gaps: Sequence[SourceGap]) -> tuple[Anomaly, ...]:
    """把未解决缺口翻成异常条目：全源失败 → fail，其余 → warn。

    只读 `market_data_gap`，不写任何东西；成功采集后由 `SqlGapRecorder.resolve`
    把行置为已解决，这里自然消失。
    """
    anomalies: list[Anomaly] = []
    for gap in gaps:
        where = gap.data_point if not gap.code else f"{gap.data_point}:{gap.code}"
        severity: HealthSeverity = (
            "fail" if gap.error_type == "all_sources_failed" else "warn"
        )
        anomalies.append(
            Anomaly(
                severity=severity,
                message=(
                    f"采集缺口 {gap.trade_date} {where}：{gap.error_type}"
                    f"（尝试 {gap.attempts} 次，最近 {to_beijing_iso(gap.last_seen_at)}；"
                    f"来源 {gap.source or '全部候选源'}）"
                ),
            )
        )
    return tuple(anomalies)


# ---------------------------------------------------------------- LHB 投资者分类行 code 巡检
# 为什么要单独一条：「严重异常波动」榜的席位是投资者分类行（五类、类别相互重叠），
# 派生净额与展示必须整行剔除，判据硬编码了上游的 `seat_code`
# （`shared/kernel/lhb.py`）。东财若给分类行换了新 code（名称不变也会漏：有 code
# 时只认 code），剔除会**静默失效**——派生净额和页面席位数组重新变脏，没有任何
# 现成信号。这里在数据健康看板里核对：窗口内每条「严重异常」榜记录的席位行里
# 是否仍能看到已知分类 code。
#
# 为什么不是「最近 N 个 LHB 交易日里出现过该 code」：分类行只在严重异常榜出现，
# 这类榜是稀疏事件（真库 2026-11-30~12-08 的 7 个 LHB 日里只有 2 天有）。按「N 天
# 内必须出现」判会把「最近没有严重异常榜」误报成「上游换码」，天天狼来了。按
# **记录**核对则只在真有分类行可查时下结论；窗口内没有这类榜就安静不报。

#: 回看的 LHB 交易日数（按 `lhb_record` 里出现过的交易日倒序，不是自然日）。
INVESTOR_CATEGORY_LOOKBACK_LHB_DAYS = 20

#: 分类行判据失效的修复建议：换码只能人工确认后改常量 + 重算派生。
INVESTOR_CATEGORY_REPAIR = RepairAdvice(
    mode="manual",
    action=(
        "核对 lhb_seat 里该记录的席位名与 code；确认是投资者分类行后，把新 code "
        "补进 app/shared/kernel/lhb.py 的 INVESTOR_CATEGORY_SEAT_CODES，并用 "
        "scripts/backfill_lhb_derived.py 重算受影响交易日的派生表"
    ),
    reason="分类行判据依赖上游硬编码取值，换码/换名要人工确认后更新，不能自动改",
)


@dataclass(frozen=True, slots=True)
class InvestorCategorySeatRecord:
    """一条「严重异常波动」榜记录的席位分类行核对事实（只读聚合，storage 在 marketdata 域）。"""

    trade_date: date
    trade_id: str
    code: str
    seat_rows: int
    #: `seat_code` 命中已知投资者分类 code 的席位行数（判据仍生效的信号）。
    category_code_rows: int
    #: `seat_name` 命中分类行名称的行数（code 缺失时的兜底判据）。
    category_name_rows: int


def investor_category_seat_anomalies(
    records: Sequence[InvestorCategorySeatRecord],
) -> tuple[Anomaly, ...]:
    """把「严重异常榜记录的席位行核对事实」翻成异常条目（warn）。

    判定（逐条记录）：
    - 席位行 0 条：明细缺席位是采集完整性问题，由 LHB 表新鲜度/席位为 0 的 warning
      负责，这里不重复报；
    - 有任一席位行命中已知分类 code：判据仍生效，不报；
    - 无 code 命中但名称命中：名称兜底还能剔除，但 code 判据已失效 → warn；
    - code 与名称都不命中：若上游仍按分类行发布，剔除完全失效 → warn。
    窗口内没有严重异常榜记录时拿到空序列、安静返回——「最近没发生」不构成异常。
    """
    known_codes = "/".join(sorted(INVESTOR_CATEGORY_SEAT_CODES))
    anomalies: list[Anomaly] = []
    for record in records:
        if record.seat_rows <= 0 or record.category_code_rows > 0:
            continue
        where = f"LHB 严重异常榜 {record.trade_date} {record.code}（trade_id {record.trade_id}）"
        if record.category_name_rows > 0:
            message = (
                f"{where} 的 {record.seat_rows} 条席位行没有已知分类行 seat_code"
                f"（{known_codes}），只有名称命中分类行——上游可能已更换分类行 code，"
                "名称兜底尚可剔除，但 code 判据已失效，请更新判据并重算派生"
            )
        else:
            message = (
                f"{where} 的 {record.seat_rows} 条席位行既无已知分类行 seat_code"
                f"（{known_codes}）、也无分类行名称——投资者分类行剔除判据可能已完全失效"
                "（上游换码/换名），请人工核对席位明细后更新判据"
            )
        anomalies.append(
            Anomaly(severity="warn", message=message, repair=INVESTOR_CATEGORY_REPAIR)
        )
    return tuple(anomalies)


@dataclass(frozen=True, slots=True)
class DayDropGap:
    """当日入库条数不足前一交易日阈值（`kline_daily` 整天缺行的事故口径）。"""

    table: str
    trade_date: date
    previous_trade_date: date
    rows: int
    previous_rows: int
    ratio: float
    threshold: float

    def to_payload(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "trade_date": self.trade_date.isoformat(),
            "previous_trade_date": self.previous_trade_date.isoformat(),
            "rows": self.rows,
            "previous_rows": self.previous_rows,
            "ratio": round(self.ratio, 4),
            "threshold": self.threshold,
        }


def should_check_day_drop(*, expected: date, now: datetime) -> bool:
    """现在是否该判「当日 vs 前一日」。

    当天还没到 `DAY_DROP_AFTER` 时当天的日线本来就没入库，拿 0 行去比只会误报；
    过了时点、或已经是次日（`expected < today`，缺行没人补就持续可见）都该判。
    """
    moment = now.astimezone(CN_TZ)
    return expected < moment.date() or moment.timetz().replace(tzinfo=None) >= DAY_DROP_AFTER


def evaluate_day_drop(
    table: str,
    *,
    trade_date: date,
    previous_trade_date: date,
    rows: int,
    previous_rows: int,
    threshold: float,
) -> DayDropGap | None:
    """当日条数跌破前一交易日 `threshold` 即返回缺口；前一日没有可比基线返回 None。"""
    if previous_rows <= 0:
        return None
    ratio = rows / previous_rows
    if ratio >= threshold:
        return None
    return DayDropGap(
        table=table,
        trade_date=trade_date,
        previous_trade_date=previous_trade_date,
        rows=rows,
        previous_rows=previous_rows,
        ratio=ratio,
        threshold=threshold,
    )


def day_drop_message(gap: DayDropGap) -> str:
    return (
        f"{gap.table} {gap.trade_date} 只入库 {gap.rows} 行，"
        f"不足前一交易日 {gap.previous_trade_date} {gap.previous_rows} 行的 "
        f"{gap.threshold:.0%}（当日采集疑似失败）"
    )


def day_drop_anomalies(gaps: Sequence[DayDropGap]) -> tuple[Anomaly, ...]:
    """当日腰斩一律 fail：日线缺整天会让回测/风情/榜单全部读到旧数据。"""
    return tuple(
        Anomaly(
            severity="fail",
            message=day_drop_message(gap),
            repair=table_repair_advice(gap.table),
            table=gap.table,
        )
        for gap in gaps
    )


@dataclass(frozen=True, slots=True)
class DataHealthReport:
    as_of: datetime
    latest_trade_date: date
    tables: tuple[TableFreshness, ...]
    orphans: dict[str, int]
    anomalies: tuple[Anomaly, ...]
    schedule: tuple[ScheduleCheck, ...] = ()
    source_gaps: tuple[SourceGap, ...] = ()
    day_drops: tuple[DayDropGap, ...] = ()

    @property
    def summary(self) -> dict[str, int]:
        """按表统计：多少张表正常 / 告警 / 异常（23 张表之和）。"""
        counts: dict[str, int] = {"ok": 0, "warn": 0, "fail": 0}
        for table in self.tables:
            counts[STATUS_SEVERITY[table.status]] += 1
        return counts

    def to_payload(self) -> dict[str, Any]:
        return {
            "as_of": to_beijing_iso(self.as_of),
            "latest_trade_date": self.latest_trade_date.isoformat(),
            "summary": self.summary,
            "tables": [table.to_payload() for table in self.tables],
            "orphans": dict(self.orphans),
            "anomalies": [anomaly.to_payload() for anomaly in self.anomalies],
            "schedule": [check.to_payload() for check in self.schedule],
            "source_gaps": [gap.to_payload() for gap in self.source_gaps],
            "day_drops": [gap.to_payload() for gap in self.day_drops],
        }


def trading_lag(latest: date, expected: date, trading_days: Sequence[date]) -> int:
    """`latest` 落后 `expected` 几个交易日（(latest, expected] 闭区间计数）。

    `latest` 已经晚于最近交易日（例如周末入库）时返回 0——那不是"落后"。
    """
    if latest >= expected:
        return 0
    return max(0, bisect_right(trading_days, expected) - bisect_right(trading_days, latest))


def recent_trading_days(
    trading_days: Sequence[date], before: date, count: int = BASELINE_WINDOW
) -> tuple[date, ...]:
    """`before` 之前（不含）最近 `count` 个交易日。"""
    index = bisect_left(trading_days, before)
    return tuple(trading_days[max(0, index - count) : index])


def median_baseline(counts: Mapping[date, int]) -> int | None:
    """近 N 个交易日行数的中位数；没有样本返回 None。"""
    values = sorted(value for value in counts.values() if value >= 0)
    if not values:
        return None
    middle = len(values) // 2
    if len(values) % 2:
        return values[middle]
    return (values[middle - 1] + values[middle]) // 2


def waits_for_publish(
    spec: TableSpec,
    *,
    latest: date | None,
    expected: date,
    now: datetime,
) -> bool:
    """今天是交易日、当天的数据还没到发布时点、且之前的数据都在 → 「等上游发布」。

    只对当天生效：次日（`expected < today`）还没补上，必须继续算落后，不能因为过了
    零点就放行。空表（`latest is None`）也不算等待——从没采过数据是真问题。
    """
    if spec.publish_after is None or latest is None:
        return False
    moment = now.astimezone(CN_TZ)
    today = moment.date()
    if expected != today or latest >= expected:
        return False
    return moment.timetz().replace(tzinfo=None) < spec.publish_after


def classify_status(
    *,
    rows: int,
    latest: date | None,
    lag_days: int | None,
    is_trading_day: bool,
    check_dirty: bool,
    latest_rows: int | None = None,
    baseline: int | None = None,
    waiting_publish: bool = False,
) -> DataHealthStatus:
    """判定优先级：empty > waiting > dirty > incomplete > stale > ok。

    `incomplete` 放在 `stale` 前面：最新一天行数腰斩时，"不完整"比"落后"更可行动。
    `waiting` 只表示「上游今天还没到发布时点」，不计异常；过了时点自然落回 stale。
    """
    if rows <= 0 or latest is None:
        return "empty"
    if waiting_publish:
        return "waiting"
    if check_dirty and not is_trading_day:
        return "dirty"
    if (
        latest_rows is not None
        and baseline is not None
        and baseline > 0
        and latest_rows < baseline * INCOMPLETE_THRESHOLD
    ):
        return "incomplete"
    if lag_days is not None and lag_days > 0:
        return "stale"
    return "ok"


def freshness_message(
    table: str,
    status: DataHealthStatus,
    *,
    latest: date | None,
    expected: date | None,
    lag_days: int | None,
    date_column: str = "trade_date",
    latest_rows: int | None = None,
    baseline: int | None = None,
    dirty_rows: int | None = None,
) -> str:
    """一条表级异常的人话描述。

    看板（`build_anomalies`）与盘后新鲜度守卫（`CheckDataFreshness`）共用这一处措辞，
    避免同一个问题在两处说成两种样子。守卫拿不到行数/基线时只说「低于基线」。
    """
    latest_text = _iso(latest) or "—"
    expected_text = _iso(expected) or "—"
    if status == "empty":
        return f"{table} 没有任何数据（{date_column} 为空）"
    if status == "dirty":
        if dirty_rows is None:
            return f"{table} 有数据写在非交易日 {latest_text}"
        return f"{table} 有 {dirty_rows} 行写在非交易日 {latest_text}"
    if status == "incomplete":
        if latest_rows is None or baseline is None:
            return f"{table} {latest_text} 行数低于基线（详见数据健康看板）"
        return (
            f"{table} {latest_text} 只有 {latest_rows} 行，"
            f"低于基线 {baseline} 的 {round(INCOMPLETE_THRESHOLD * 100)}%"
        )
    # `ingested_at` 表的「最后数据日」是入库日，说「停在」会被读成交易日缺失。
    stuck = "停在" if date_column == "trade_date" else "最后入库"
    return (
        f"{table} {stuck} {latest_text}，"
        f"落后最近交易日 {expected_text} 共 {lag_days} 个交易日"
    )


def table_repair_advice(table: str) -> RepairAdvice:
    """表级异常的修复建议：能自动修指向一键修复，不能修说清为什么。"""
    spec = REPAIR_BY_TABLE.get(table)
    if spec is not None:
        if spec.kind in ("manual", "none"):
            return RepairAdvice(mode=spec.kind, action=spec.description)
        return RepairAdvice(mode="auto", action=spec.description)
    return RepairAdvice(
        mode="none",
        action="只能知道：上游不提供历史，看板无法补采",
        reason=UNREPAIRABLE_REASON.get(table, "该表没有可用的修复方式"),
    )


#: 孤儿检查的修复建议。`capital_account` 有受控动作（归档），其余只能人工核对。
ORPHAN_REPAIR: Mapping[str, RepairAdvice] = {
    "principal": RepairAdvice(
        mode="manual",
        action="核对无引用的 principal 是否为历史注册残留，确认后人工清理",
        reason="多为注册残留、不影响在跑的账户，但删改前要人确认没有外部引用",
    ),
    "capital_account": RepairAdvice(
        mode="manual",
        action="先预览再归档该账户（只归档不删除，可恢复）",
        reason="孤儿账户需要人确认是测试数据还是真实资产",
    ),
    "user_capital": RepairAdvice(
        mode="manual",
        action="确认归属后补建 principal 或归档该行",
        reason="资金记录挂在缺失的 principal 上，改动直接影响账务，需人工核对",
    ),
    "wake_policy": RepairAdvice(
        mode="none",
        action="只能知道：唤醒策略挂在缺失的 agent 上，删除需人确认",
        reason="删掉会改变 agent 的唤醒行为，没有安全的自动恢复路径",
    ),
    "oms_position": RepairAdvice(
        mode="manual",
        action="核对代码并补 securities 主数据，或确认后清理该行",
        reason="持仓是账务数据，不能自动删改",
    ),
}

#: 时点任务 / 板块对拍：错过窗口后只能人工补，自动跑会写出错误时点的数据。
SCHEDULE_REPAIR = RepairAdvice(
    mode="manual",
    action="确认上游仍可取后，在窗口内手动补跑该时点任务",
    reason="时点任务错过窗口无法自动补采（如竞价快照上游不提供历史）",
)
SECTOR_FLOW_REPAIR = RepairAdvice(
    mode="manual",
    action="核对板块成分表是否过期、个股资金流是否采全，再重跑对拍",
    reason="本地 Σ成分股口径与上游的差异需要人判断是哪一侧错了",
)


def build_anomalies(
    tables: Sequence[TableFreshness],
    *,
    latest_rows: Mapping[str, int],
    baselines: Mapping[str, int],
    dirty_rows: Mapping[str, int],
    orphans: Mapping[str, int],
    principal_total: int,
    orphan_accounts: Sequence[OrphanAccountRef],
) -> tuple[Anomaly, ...]:
    """把三类检查结果翻成人话，fail 在前、warn 次之、ok 不列。

    每条异常都带 `repair`：看板据此分成「能自动修 / 需要人决定 / 只能知道」三块，
    「修复全部」只挑 `mode="auto"` 的，其余原样列进 skipped 交给人。
    """
    anomalies: list[Anomaly] = []

    for table in tables:
        severity = STATUS_SEVERITY[table.status]
        if severity == "ok":
            continue
        anomalies.append(
            Anomaly(
                severity=severity,
                message=freshness_message(
                    table.table,
                    table.status,
                    latest=table.latest,
                    expected=table.expected,
                    lag_days=table.lag_days,
                    date_column=table.date_column,
                    latest_rows=latest_rows.get(table.table),
                    baseline=baselines.get(table.table),
                    dirty_rows=dirty_rows.get(table.table),
                ),
                repair=table_repair_advice(table.table),
                table=table.table,
            )
        )

    principal_orphans = orphans.get("principal", 0)
    if principal_orphans:
        anomalies.append(
            Anomaly(
                severity=ORPHAN_SEVERITY["principal"],
                message=(
                    f"principal 表 {principal_total} 行中 {principal_orphans} 行"
                    "没有任何 user_account/agent 引用"
                ),
                repair=ORPHAN_REPAIR["principal"],
            )
        )

    account_orphans = orphans.get("capital_account", 0)
    for account in orphan_accounts[:ORPHAN_DETAIL_LIMIT]:
        anomalies.append(
            Anomaly(
                severity=ORPHAN_SEVERITY["capital_account"],
                message=(
                    f"capital_account #{account.id} 的 principal_id={account.principal_id} "
                    f"在 principal 表不存在，挂 {_money(account.cash)} 元现金"
                ),
                repair=ORPHAN_REPAIR["capital_account"],
                subject_type="capital_account",
                subject_id=account.id,
            )
        )
    if account_orphans > len(orphan_accounts[:ORPHAN_DETAIL_LIMIT]):
        remaining = account_orphans - len(orphan_accounts[:ORPHAN_DETAIL_LIMIT])
        anomalies.append(
            Anomaly(
                severity=ORPHAN_SEVERITY["capital_account"],
                message=f"capital_account 另有 {remaining} 个孤儿账户未列出",
                repair=ORPHAN_REPAIR["capital_account"],
            )
        )

    orphan_messages = {
        "user_capital": "user_capital 有 {n} 行 principal_id 在 principal 表不存在",
        "wake_policy": "wake_policy 有 {n} 行 agent_id 在 agent 表不存在",
        "oms_position": "oms_position 有 {n} 行 code 不在 securities 表",
    }
    for check, template in orphan_messages.items():
        count = orphans.get(check, 0)
        if count:
            anomalies.append(
                Anomaly(
                    severity=ORPHAN_SEVERITY[check],
                    message=template.format(n=count),
                    repair=ORPHAN_REPAIR[check],
                )
            )

    return tuple(
        sorted(anomalies, key=lambda item: 0 if item.severity == "fail" else 1)
    )


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _money(value: Decimal | None) -> str:
    if value is None:
        return "0.00"
    return f"{Decimal(value).quantize(Decimal('0.01'))}"


__all__ = [
    "BASELINE_WINDOW",
    "DAY_DROP_AFTER",
    "DAY_DROP_RATIO",
    "INCOMPLETE_THRESHOLD",
    "INGESTED_AT_TABLES",
    "INVESTOR_CATEGORY_LOOKBACK_LHB_DAYS",
    "INVESTOR_CATEGORY_REPAIR",
    "LHB_PUBLISH_AFTER",
    "LHB_TABLES",
    "MAX_REPAIR_DAYS",
    "MEDIAN_BASELINE_TABLES",
    "ORPHAN_CHECKS",
    "ORPHAN_DETAIL_LIMIT",
    "ORPHAN_REPAIR",
    "ORPHAN_SEVERITY",
    "READ_PERMISSION",
    "REFERENCE_BASELINE_TABLES",
    "REPAIR_BY_TABLE",
    "SCHEDULE_CHECKS",
    "SCHEDULE_REPAIR",
    "SCHEDULE_STATUS_SEVERITY",
    "SECTOR_FLOW_REPAIR",
    "STATUS_SEVERITY",
    "TABLE_LABELS",
    "TABLE_SPECS",
    "TRADE_DATE_TABLES",
    "UNREPAIRABLE_REASON",
    "AccountArchiveFacts",
    "AccountArchivePlan",
    "Anomaly",
    "DataHealthReport",
    "DataHealthStatus",
    "DayDropGap",
    "HealthSeverity",
    "InvestorCategorySeatRecord",
    "OrphanAccountRef",
    "RepairAdvice",
    "RepairKind",
    "RepairMode",
    "RepairSpec",
    "ScheduleCheck",
    "ScheduleCheckSpec",
    "ScheduleStatus",
    "TableFreshness",
    "TableSpec",
    "TableStat",
    "TaskRunSnapshot",
    "build_anomalies",
    "classify_status",
    "day_drop_anomalies",
    "day_drop_message",
    "evaluate_day_drop",
    "evaluate_schedule",
    "freshness_message",
    "investor_category_seat_anomalies",
    "median_baseline",
    "plan_orphan_archive",
    "recent_trading_days",
    "schedule_anomalies",
    "should_check_day_drop",
    "trading_lag",
    "waits_for_publish",
]
