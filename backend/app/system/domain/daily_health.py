"""每日巡检的运维侧判定：后台任务失败 / 长事务 / 唤醒积压 / 未收口缺口。

只做判定与措辞，数据由 `OpsProbe` 给。表新鲜度那套在 `data_health.py`，这里只补
「表看着是新的、但系统其实在带病跑」的四类问题：
- 后台任务 error（采集任务报错，表可能停在旧日期，也可能只是单次抖动）；
- 长时间 `idle in transaction`（2026-12-04 现场：日线任务把读事务挂了 11 分钟，
  堵死同库 `CREATE INDEX CONCURRENTLY`，还挡 autovacuum）；
- 唤醒积压（queued 长时间没人领，说明执行端掉线或全在跑长任务）；
- 未收口的数据缺口（`market_data_gap.resolved_at is null`，全源失败最重）。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.system.domain.data_health import Anomaly, HealthSeverity

#: 后台任务近 24h 报错到这个数就按 fail 算（零星抖动只报 warn）。
TASK_ERROR_FAIL_THRESHOLD = 5
#: `idle in transaction` 超过这个秒数按 fail 算（60s 起先报 warn）。
LONG_TX_WARN_SECONDS = 60
LONG_TX_FAIL_SECONDS = 300
#: 排队超过这个分钟数还没人领，算「卡住」而不是「正在排队」。
WAKE_STALE_MINUTES = 30
#: 卡住的唤醒超过这个条数按 fail 算。
WAKE_STALE_FAIL_THRESHOLD = 10
#: 未收口缺口里「全源失败」超过这个小时数还没恢复，按 fail 算。
GAP_FAIL_HOURS = 24

_SEVERITY_RANK: dict[str, int] = {"ok": 0, "warn": 1, "fail": 2}


@dataclass(frozen=True, slots=True)
class TaskRunFailure:
    task_name: str
    error_count: int
    last_started_at: datetime | None = None
    last_error: str | None = None


@dataclass(frozen=True, slots=True)
class LongTransactions:
    count: int = 0
    max_seconds: int = 0
    sample_query: str | None = None


@dataclass(frozen=True, slots=True)
class WakeBacklog:
    queued: int = 0
    queued_stale: int = 0
    running: int = 0
    dead: int = 0


@dataclass(frozen=True, slots=True)
class OpenGaps:
    total: int = 0
    all_sources_failed: int = 0
    oldest_first_seen: datetime | None = None


@dataclass(frozen=True, slots=True)
class OpsSnapshot:
    task_failures: Sequence[TaskRunFailure] = field(default_factory=tuple)
    long_transactions: LongTransactions = field(default_factory=LongTransactions)
    wake_backlog: WakeBacklog = field(default_factory=WakeBacklog)
    open_gaps: OpenGaps = field(default_factory=OpenGaps)

    def to_payload(self) -> dict:
        return {
            "task_failures": [
                {
                    "task_name": item.task_name,
                    "error_count": item.error_count,
                    "last_started_at": (
                        item.last_started_at.isoformat() if item.last_started_at else None
                    ),
                    "last_error": (item.last_error or "")[:300] or None,
                }
                for item in self.task_failures
            ],
            "long_transactions": {
                "count": self.long_transactions.count,
                "max_seconds": self.long_transactions.max_seconds,
                "sample_query": self.long_transactions.sample_query,
            },
            "wake_backlog": {
                "queued": self.wake_backlog.queued,
                "queued_stale": self.wake_backlog.queued_stale,
                "running": self.wake_backlog.running,
                "dead": self.wake_backlog.dead,
            },
            "open_gaps": {
                "total": self.open_gaps.total,
                "all_sources_failed": self.open_gaps.all_sources_failed,
                "oldest_first_seen": (
                    self.open_gaps.oldest_first_seen.isoformat()
                    if self.open_gaps.oldest_first_seen
                    else None
                ),
            },
        }


def _short(text: str | None, limit: int = 120) -> str:
    text = (text or "").strip().replace("\n", " ")
    return text if len(text) <= limit else text[:limit] + "…"


def ops_anomalies(
    snapshot: OpsSnapshot, *, now: datetime | None = None
) -> tuple[Anomaly, ...]:
    """把运维快照折成人话异常；severity 只有 warn / fail 两种。"""
    now = now or datetime.now(UTC)
    out: list[Anomaly] = []

    for item in snapshot.task_failures:
        if item.error_count <= 0:
            continue
        severity: HealthSeverity = (
            "fail" if item.error_count >= TASK_ERROR_FAIL_THRESHOLD else "warn"
        )
        out.append(
            Anomaly(
                severity=severity,
                message=(
                    f"后台任务 {item.task_name} 近 24h 报错 {item.error_count} 次"
                    f"（最近：{_short(item.last_error) or '无错误文本'}）"
                ),
                table="task_run",
            )
        )

    tx = snapshot.long_transactions
    if tx.count > 0:
        severity = "fail" if tx.max_seconds >= LONG_TX_FAIL_SECONDS else "warn"
        out.append(
            Anomaly(
                severity=severity,
                message=(
                    f"{tx.count} 个数据库连接 idle in transaction 超过 "
                    f"{LONG_TX_WARN_SECONDS}s，最长 {tx.max_seconds}s"
                    f"（{_short(tx.sample_query, 80) or '无样本'}）：会挡住 DDL 与 autovacuum"
                ),
                table="pg_stat_activity",
            )
        )

    backlog = snapshot.wake_backlog
    if backlog.queued_stale > 0:
        severity = (
            "fail" if backlog.queued_stale >= WAKE_STALE_FAIL_THRESHOLD else "warn"
        )
        out.append(
            Anomaly(
                severity=severity,
                message=(
                    f"{backlog.queued_stale} 条唤醒排队超过 {WAKE_STALE_MINUTES} 分钟没人认领"
                    f"（排队 {backlog.queued} / 运行 {backlog.running}）"
                    "：执行端可能掉线或卡在长任务里"
                ),
                table="wake_queue",
            )
        )
    if backlog.dead > 0:
        out.append(
            Anomaly(
                severity="warn",
                message=f"{backlog.dead} 条唤醒已判死（重试额度耗尽），看 wake_queue.item_receipts",
                table="wake_queue",
            )
        )

    gaps = snapshot.open_gaps
    if gaps.all_sources_failed > 0:
        since = gaps.oldest_first_seen
        # 刚进来的缺口是「今天上游抖了一下」，超过一天还收不了口才是真问题。
        stale = since is not None and (now - since) >= timedelta(hours=GAP_FAIL_HOURS)
        out.append(
            Anomaly(
                severity="fail" if stale else "warn",
                message=(
                    f"{gaps.all_sources_failed} 个数据点全源失败且未收口"
                    f"（未收口缺口共 {gaps.total} 条"
                    + (f"，最早 {since.strftime('%m-%d %H:%M')}" if since else "")
                    + "）"
                ),
                table="market_data_gap",
            )
        )
    elif gaps.total > 0:
        out.append(
            Anomaly(
                severity="warn",
                message=f"{gaps.total} 条数据缺口还没收口（market_data_gap.resolved_at 为空）",
                table="market_data_gap",
            )
        )

    return tuple(out)


def worst_severity(severities: Sequence[str]) -> HealthSeverity:
    best: HealthSeverity = "ok"
    for severity in severities:
        if _SEVERITY_RANK.get(severity, 0) > _SEVERITY_RANK[best]:
            best = severity  # type: ignore[assignment]
    return best
