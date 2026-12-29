"""每日数据健康巡检：收盘采集落定后把「数据 + 运维」一起体检一遍，并留一份日报。

和 16:30 的 `data-freshness` 守卫的分工：
- 16:30 守卫只回答「哪张表没进当天数据 / 哪个时点任务没跑」，fail 才发事件；
- 本用例在 20:30（龙虎榜轮询窗口关闭之后）再跑一遍全量健康看板，**额外**带上四类
  运维探针（后台任务报错、`idle in transaction`、唤醒积压、未收口缺口），并把结论
  写成 `logs/data-health/<交易日>.md`，后台任务页能回看每一天的结论。

发不发事件：只有 worst severity = fail 才发一条按日去重的 `system.data_gap`
（`scope=daily_health`），避免和 16:30 守卫重复轰炸 owner；warn 只进日报与 task_run。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol

from app.shared.events.domain.models import NewEvent
from app.shared.kernel.time import now_cn, to_beijing_iso
from app.system.domain.daily_health import OpsSnapshot, ops_anomalies, worst_severity
from app.system.domain.data_health import (
    STATUS_SEVERITY,
    Anomaly,
    DataHealthReport,
    HealthSeverity,
)

logger = logging.getLogger(__name__)

#: 日报默认落在 backend/logs/data-health/ 下（service 的 WorkingDirectory 就是 backend）。
DEFAULT_REPORT_DIR = Path("logs/data-health")


class HealthPort(Protocol):
    async def execute(self) -> DataHealthReport: ...


class OpsProbePort(Protocol):
    async def snapshot(self) -> OpsSnapshot: ...


class EventPublisher(Protocol):
    async def execute(
        self,
        event: NewEvent,
        *,
        commit: bool = True,
        wake_agents: bool = True,
    ) -> Any: ...


@dataclass(frozen=True, slots=True)
class DailyHealthOutcome:
    as_of: datetime
    latest_trade_date: date
    severity: HealthSeverity
    anomalies: tuple[Anomaly, ...]
    table_summary: dict[str, int]
    ops: OpsSnapshot
    report_path: str | None

    def to_payload(self) -> dict[str, Any]:
        return {
            "as_of": to_beijing_iso(self.as_of),
            "latest_trade_date": self.latest_trade_date.isoformat(),
            "severity": self.severity,
            "anomaly_count": len(self.anomalies),
            "failures": [
                anomaly.to_payload()
                for anomaly in self.anomalies
                if anomaly.severity == "fail"
            ],
            "table_summary": dict(self.table_summary),
            "ops": self.ops.to_payload(),
            "report_path": self.report_path,
        }


class RunDailyDataHealth:
    def __init__(
        self,
        health: HealthPort,
        probe: OpsProbePort,
        publisher: EventPublisher | None = None,
        *,
        report_dir: Path | None = None,
    ) -> None:
        self._health = health
        self._probe = probe
        self._publisher = publisher
        self._report_dir = report_dir or DEFAULT_REPORT_DIR

    async def execute(self) -> dict[str, Any]:
        report = await self._health.execute()
        snapshot = await self._probe.snapshot()

        anomalies: tuple[Anomaly, ...] = (*report.anomalies, *ops_anomalies(snapshot))
        severity = worst_severity(
            [anomaly.severity for anomaly in anomalies]
            + [STATUS_SEVERITY[table.status] for table in report.tables]
        )
        report_path = self._write_report(report, snapshot, anomalies, severity)

        for anomaly in anomalies:
            logger.warning("数据健康巡检[%s]：%s", anomaly.severity, anomaly.message)

        if severity == "fail" and self._publisher is not None:
            await self._publish_fail(report, snapshot, anomalies)

        outcome = DailyHealthOutcome(
            as_of=now_cn(),
            latest_trade_date=report.latest_trade_date,
            severity=severity,
            anomalies=anomalies,
            table_summary=report.summary,
            ops=snapshot,
            report_path=str(report_path) if report_path else None,
        )
        logger.info(
            "每日数据健康巡检完成：severity=%s 异常 %d 条（表 %s），日报 %s",
            severity,
            len(anomalies),
            report.summary,
            report_path,
        )
        return outcome.to_payload()

    async def _publish_fail(
        self,
        report: DataHealthReport,
        snapshot: OpsSnapshot,
        anomalies: tuple[Anomaly, ...],
    ) -> None:
        if self._publisher is None:  # pragma: no cover - 调用处已判空
            return
        trade_date = report.latest_trade_date.isoformat()
        fails = [anomaly for anomaly in anomalies if anomaly.severity == "fail"]
        await self._publisher.execute(
            NewEvent(
                type="system.data_gap",
                subject_type="system",
                subject_id="data-health-daily",
                payload={
                    "scope": "daily_health",
                    "trade_date": trade_date,
                    # 通知模板（`_system_alert`）吃的是 alert_count / first_alert，
                    # 这里同时给 anomaly_count 便于后台排查。
                    "anomaly_count": len(anomalies),
                    "alert_count": len(anomalies),
                    "fail_count": len(fails),
                    "tables": sorted({a.table for a in fails if a.table}),
                    "first_failure": fails[0].to_payload() if fails else None,
                    "first_alert": (
                        {"kind": "anomaly", **fails[0].to_payload()} if fails else None
                    ),
                    "ops": snapshot.to_payload(),
                },
                dedupe_key=f"daily_health:{trade_date}",
                origin="scheduler",
                as_of=report.as_of,
            ),
            wake_agents=False,
            commit=False,
        )

    def _write_report(
        self,
        report: DataHealthReport,
        snapshot: OpsSnapshot,
        anomalies: tuple[Anomaly, ...],
        severity: HealthSeverity,
    ) -> Path | None:
        try:
            self._report_dir.mkdir(parents=True, exist_ok=True)
            path = self._report_dir / f"{report.latest_trade_date.isoformat()}.md"
            path.write_text(
                self._render_markdown(report, snapshot, anomalies, severity),
                encoding="utf-8",
            )
            return path
        except OSError:  # 盘满/只读：日报写不出来不该让巡检整体失败
            logger.warning(
                "数据健康日报写入失败（目录 %s）", self._report_dir, exc_info=True
            )
            return None

    def _render_markdown(
        self,
        report: DataHealthReport,
        snapshot: OpsSnapshot,
        anomalies: tuple[Anomaly, ...],
        severity: HealthSeverity,
    ) -> str:
        lines = [
            f"# 数据健康日报 · {report.latest_trade_date.isoformat()}",
            "",
            f"- 生成时间：{to_beijing_iso(now_cn())}",
            f"- 结论：**{severity}**",
            (
                f"- 表：ok {report.summary['ok']} / warn {report.summary['warn']}"
                f" / fail {report.summary['fail']}"
            ),
            f"- 异常：{len(anomalies)} 条",
            "",
            "## 异常",
            "",
        ]
        if anomalies:
            for anomaly in sorted(
                anomalies,
                key=lambda item: {"fail": 0, "warn": 1, "ok": 2}[item.severity],
            ):
                table = f"`{anomaly.table}` " if anomaly.table else ""
                lines.append(f"- **{anomaly.severity}** {table}{anomaly.message}")
        else:
            lines.append("- 无")

        backlog = snapshot.wake_backlog
        tx = snapshot.long_transactions
        gaps = snapshot.open_gaps
        lines += [
            "",
            "## 运维快照",
            "",
            f"- 后台任务近 24h 报错：{len(snapshot.task_failures)} 个任务有 error",
            f"- `idle in transaction` > 60s：{tx.count} 个（最长 {tx.max_seconds}s）",
            (
                f"- 唤醒队列：排队 {backlog.queued}（超 30 分钟 {backlog.queued_stale}）"
                f" / 运行 {backlog.running} / 判死 {backlog.dead}"
            ),
            f"- 未收口缺口：{gaps.total} 条（全源失败 {gaps.all_sources_failed}）",
            "",
            "## 非 ok 的表",
            "",
        ]
        stale_tables = [table for table in report.tables if table.status != "ok"]
        if stale_tables:
            lines.append("| 表 | 状态 | 最新 | 期望 | 落后(交易日) |")
            lines.append("| --- | --- | --- | --- | --- |")
            for table in stale_tables:
                lines.append(
                    f"| {table.table} | {table.status} | "
                    f"{table.latest.isoformat() if table.latest else '—'} | "
                    f"{table.expected.isoformat() if table.expected else '—'} | "
                    f"{table.lag_days if table.lag_days is not None else '—'} |"
                )
        else:
            lines.append("- 无")
        lines += ["", "## 时点任务", ""]
        if report.schedule:
            for check in report.schedule:
                lines.append(
                    f"- {check.task_name}：{check.status}"
                    + (f" — {check.message}" if check.message else "")
                )
        else:
            lines.append("- 无")
        return "\n".join(lines) + "\n"
