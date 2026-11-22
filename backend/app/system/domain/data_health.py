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
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

# 只读看板复用配置中心的读权限点。任务描述里的 `system:config:read` 并未在迁移中
# 种子（见 `alembic/versions/20261120_b7c1d2e3f4a5_admin_auth.py` 的 OPERATOR/ANALYST
# 权限集合），而本片要求"不加迁移"；`config:param:read` 语义即"读配置"，
# operator / analyst 都已持有，不会把只读看板挡在门外。
READ_PERMISSION = "config:param:read"

DataHealthStatus = Literal["ok", "stale", "empty", "dirty", "incomplete"]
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

STATUS_SEVERITY: Mapping[DataHealthStatus, HealthSeverity] = {
    "ok": "ok",
    "stale": "warn",
    "incomplete": "warn",
    "empty": "fail",
    "dirty": "fail",
}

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
    """一张表的健康检查定义：表名 + 用来判新鲜度的日期列。"""

    table: str
    date_column: str


#: 有 `trade_date` 的 19 张表。
TRADE_DATE_TABLES: tuple[TableSpec, ...] = tuple(
    TableSpec(table=name, date_column="trade_date")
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
        "margin_north_daily",
        "pool_flow",
        "zt_reason",
        "stock_flow",
        "candidates",
    )
)

#: 只有入库时间、没有业务日期的 4 张表。
INGESTED_AT_TABLES: tuple[TableSpec, ...] = tuple(
    TableSpec(table=name, date_column="ingested_at")
    for name in ("news", "sector_member", "sector_meta", "securities")
)

TABLE_SPECS: tuple[TableSpec, ...] = TRADE_DATE_TABLES + INGESTED_AT_TABLES


@dataclass(frozen=True, slots=True)
class TableStat:
    """仓储一次 UNION ALL 查回来的原始统计。"""

    table: str
    rows: int
    latest: date | None


@dataclass(frozen=True, slots=True)
class OrphanAccountRef:
    """`capital_account` 里 principal 不存在的账户（异常描述要用到 id 和现金）。"""

    id: int
    principal_id: int | None
    cash: Decimal | None


@dataclass(frozen=True, slots=True)
class TableFreshness:
    table: str
    date_column: str
    rows: int
    latest: date | None
    expected: date | None  # 最近交易日
    lag_days: int | None  # 交易日差（不是自然日）
    status: DataHealthStatus

    def to_payload(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "date_column": self.date_column,
            "rows": self.rows,
            "latest": _iso(self.latest),
            "expected": _iso(self.expected),
            "lag_days": self.lag_days,
            "status": self.status,
        }


@dataclass(frozen=True, slots=True)
class Anomaly:
    """一条人话异常。severity 跟着每一行走，前端才能逐条标红/标黄。"""

    severity: HealthSeverity
    message: str

    def to_payload(self) -> dict[str, str]:
        return {"severity": self.severity, "message": self.message}


@dataclass(frozen=True, slots=True)
class DataHealthReport:
    as_of: datetime
    latest_trade_date: date
    tables: tuple[TableFreshness, ...]
    orphans: dict[str, int]
    anomalies: tuple[Anomaly, ...]

    @property
    def summary(self) -> dict[str, int]:
        """按表统计：多少张表正常 / 告警 / 异常（23 张表之和）。"""
        counts: dict[str, int] = {"ok": 0, "warn": 0, "fail": 0}
        for table in self.tables:
            counts[STATUS_SEVERITY[table.status]] += 1
        return counts

    def to_payload(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "latest_trade_date": self.latest_trade_date.isoformat(),
            "summary": self.summary,
            "tables": [table.to_payload() for table in self.tables],
            "orphans": dict(self.orphans),
            "anomalies": [anomaly.to_payload() for anomaly in self.anomalies],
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


def classify_status(
    *,
    rows: int,
    latest: date | None,
    lag_days: int | None,
    is_trading_day: bool,
    check_dirty: bool,
    latest_rows: int | None = None,
    baseline: int | None = None,
) -> DataHealthStatus:
    """判定优先级：empty > dirty > incomplete > stale > ok。

    `incomplete` 放在 `stale` 前面：最新一天行数腰斩时，"不完整"比"落后"更可行动。
    """
    if rows <= 0 or latest is None:
        return "empty"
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
    """把三类检查结果翻成人话，fail 在前、warn 次之、ok 不列。"""
    anomalies: list[Anomaly] = []

    for table in tables:
        severity = STATUS_SEVERITY[table.status]
        if severity == "ok":
            continue
        latest = _iso(table.latest) or "—"
        expected = _iso(table.expected) or "—"
        if table.status == "empty":
            message = f"{table.table} 没有任何数据（{table.date_column} 为空）"
        elif table.status == "dirty":
            written = dirty_rows.get(table.table)
            if written is None:
                message = f"{table.table} 有数据写在非交易日 {latest}"
            else:
                message = f"{table.table} 有 {written} 行写在非交易日 {latest}"
        elif table.status == "incomplete":
            baseline = baselines.get(table.table)
            rows = latest_rows.get(table.table, 0)
            message = (
                f"{table.table} {latest} 只有 {rows} 行，"
                f"低于基线 {baseline} 的 {round(INCOMPLETE_THRESHOLD * 100)}%"
            )
        else:  # stale
            # `ingested_at` 表的「最后数据日」是入库日，说「停在」会被读成交易日缺失。
            stuck = "停在" if table.date_column == "trade_date" else "最后入库"
            message = (
                f"{table.table} {stuck} {latest}，"
                f"落后最近交易日 {expected} 共 {table.lag_days} 个交易日"
            )
        anomalies.append(Anomaly(severity=severity, message=message))

    principal_orphans = orphans.get("principal", 0)
    if principal_orphans:
        anomalies.append(
            Anomaly(
                severity=ORPHAN_SEVERITY["principal"],
                message=(
                    f"principal 表 {principal_total} 行中 {principal_orphans} 行"
                    "没有任何 user_account/agent 引用"
                ),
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
            )
        )
    if account_orphans > len(orphan_accounts[:ORPHAN_DETAIL_LIMIT]):
        remaining = account_orphans - len(orphan_accounts[:ORPHAN_DETAIL_LIMIT])
        anomalies.append(
            Anomaly(
                severity=ORPHAN_SEVERITY["capital_account"],
                message=f"capital_account 另有 {remaining} 个孤儿账户未列出",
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
                Anomaly(severity=ORPHAN_SEVERITY[check], message=template.format(n=count))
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
    "INCOMPLETE_THRESHOLD",
    "INGESTED_AT_TABLES",
    "MEDIAN_BASELINE_TABLES",
    "ORPHAN_CHECKS",
    "ORPHAN_DETAIL_LIMIT",
    "ORPHAN_SEVERITY",
    "READ_PERMISSION",
    "REFERENCE_BASELINE_TABLES",
    "STATUS_SEVERITY",
    "TABLE_SPECS",
    "TRADE_DATE_TABLES",
    "Anomaly",
    "DataHealthReport",
    "DataHealthStatus",
    "HealthSeverity",
    "OrphanAccountRef",
    "TableFreshness",
    "TableSpec",
    "TableStat",
    "build_anomalies",
    "classify_status",
    "median_baseline",
    "recent_trading_days",
    "trading_lag",
]
