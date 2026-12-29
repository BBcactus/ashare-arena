"""盘后数据新鲜度守卫：每天收盘后把「哪张表还停在旧交易日」自己报出来。

判定与措辞全部复用数据健康看板（`GetDataHealth` + `system/domain/data_health.py`），
本模块只回答两件事：**什么时候跑**（由调度器在交易日收盘后触发）和**怎么留痕**
（结论进 task_run 的 result，后台任务页可见；每张异常表再打一条 warning 日志）。

为什么要有这一层：看板是「人打开才看」的静态页；采集任务每天记 ok、库里却没进新数据时，
不主动跑一遍新鲜度检查，问题就只能等用户发现页面停在旧日期（2026-11-23 板块资金流
停在 11-20 就是这样暴露的）。

口径是**全部 23 张表 + 三个时点任务（09:20 基准 / 09:25 竞价 / 16:25 两融）**，不做白名单：pool_flow / market_intraday /
margin_trade_daily / overseas_kline 这些已有日更生产者的表也照查，藏起来只会让看板
「看起来很健康」；09:20 基准 / 09:25 竞价 / 16:25 两融这类时点任务的问题在表新鲜度里看不出来
（任务跑了但 0 行，表上只是「停在昨天」），必须一起报。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol

from app.shared.events.domain.models import NewEvent
from app.shared.kernel.time import to_beijing_iso
from app.system.domain.data_health import (
    STATUS_SEVERITY,
    DataHealthReport,
    HealthSeverity,
    day_drop_message,
    freshness_message,
)

logger = logging.getLogger(__name__)


class DataHealthPort(Protocol):
    """只用到 `GetDataHealth.execute()` 这一步，测试可注入假报告。"""

    async def execute(self) -> DataHealthReport: ...


class FreshnessEventPublisher(Protocol):
    """只用到发布一条运营事件；测试可注入假发布器。"""

    async def execute(
        self,
        event: NewEvent,
        *,
        commit: bool = True,
        wake_agents: bool = True,
    ) -> Any: ...


@dataclass(frozen=True, slots=True)
class FreshnessAlert:
    #: `table` = 表新鲜度；`schedule` = 时点任务（09:20 基准 / 09:25 竞价）。
    kind: str
    table: str  # schedule 告警里放 task_name
    status: str
    severity: HealthSeverity
    latest: str | None
    expected: str | None
    lag_days: int | None
    message: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "table": self.table,
            "status": self.status,
            "severity": self.severity,
            "latest": self.latest,
            "expected": self.expected,
            "lag_days": self.lag_days,
            "message": self.message,
        }


class CheckDataFreshness:
    """跑一遍健康报告，把非 ok 的表与时点任务折成告警清单。"""

    def __init__(
        self,
        health: DataHealthPort,
        publisher: FreshnessEventPublisher | None = None,
    ) -> None:
        self._health = health
        self._publisher = publisher

    async def _publish_fail_summary(
        self,
        publisher: FreshnessEventPublisher,
        report: DataHealthReport,
        alerts: list[FreshnessAlert],
        fails: list[FreshnessAlert],
    ) -> None:
        """有 fail 时发一条按交易日去重的汇总事件。

        复用 `system.data_gap`：不新增事件类型，但 payload 以 `scope=freshness` 区分
        「日终汇总」与缺口记录器的「单缺口」。`wake_agents=False` 保证目录口径
        「system.* 不唤醒 agent」不被这条运营事件破例；owner/管理员的定向站内信
        由 notification 域的旁路钩子按 payload 识别后投递。
        """
        trade_date = report.latest_trade_date.isoformat()
        payload = {
            "scope": "freshness",
            "trade_date": trade_date,
            "alert_count": len(alerts),
            "fail_count": len(fails),
            "tables": sorted({alert.table for alert in fails}),
            "first_alert": fails[0].to_payload(),
        }
        await publisher.execute(
            NewEvent(
                type="system.data_gap",
                subject_type="system",
                subject_id="data-freshness",
                payload=payload,
                dedupe_key=f"freshness:{trade_date}",
                origin="scheduler",
                as_of=report.as_of,
            ),
            wake_agents=False,
            commit=False,
        )
        logger.info(
            "盘后数据新鲜度未通过：已发布汇总事件 freshness:%s（fail=%d, alert=%d）",
            trade_date,
            len(fails),
            len(alerts),
        )

    async def execute(self) -> dict[str, Any]:
        report = await self._health.execute()
        alerts: list[FreshnessAlert] = []
        for table in report.tables:
            if table.status == "ok":
                continue
            alerts.append(
                FreshnessAlert(
                    kind="table",
                    table=table.table,
                    status=table.status,
                    severity=STATUS_SEVERITY[table.status],
                    latest=table.latest.isoformat() if table.latest else None,
                    expected=(
                        table.expected.isoformat() if table.expected else None
                    ),
                    lag_days=table.lag_days,
                    message=freshness_message(
                        table.table,
                        table.status,
                        latest=table.latest,
                        expected=table.expected,
                        lag_days=table.lag_days,
                        date_column=table.date_column,
                    ),
                )
            )
        # 当日日线整日缺行（12-03 事故）：表上只落 stale(warn) 不进通知，这里按
        # 「当天 vs 前一交易日」判 fail，16:30 守卫直接通知 owner/管理员。
        for gap in report.day_drops:
            alerts.append(
                FreshnessAlert(
                    kind="day_drop",
                    table=gap.table,
                    status="day_drop",
                    severity="fail",
                    latest=gap.trade_date.isoformat(),
                    expected=gap.previous_trade_date.isoformat(),
                    lag_days=None,
                    message=day_drop_message(gap),
                )
            )
        # 时点任务（108 片的到点检查）：表新鲜度看不出「任务跑了但 0 行」，
        # 收在同一份告警里，16:30 一次跑完两套守卫。
        for check in report.schedule:
            if check.severity == "ok":
                continue
            alerts.append(
                FreshnessAlert(
                    kind="schedule",
                    table=check.task_name,
                    status=check.status,
                    severity=check.severity,
                    latest=None,
                    expected=None,
                    lag_days=None,
                    message=check.message,
                )
            )
        # 采集缺口（P3 `market_data_gap`）：全源失败/单源无等价源不是「表停在旧日期」
        # 能表达的，单独一条 kind=source_gap，带上数据点与错误类型。
        for gap in report.source_gaps:
            severity: HealthSeverity = (
                "fail" if gap.error_type == "all_sources_failed" else "warn"
            )
            where = gap.data_point if not gap.code else f"{gap.data_point}:{gap.code}"
            alerts.append(
                FreshnessAlert(
                    kind="source_gap",
                    table=gap.data_point,
                    status=gap.error_type,
                    severity=severity,
                    latest=None,
                    expected=report.latest_trade_date.isoformat(),
                    lag_days=None,
                    message=(
                        f"{where} 采集缺口：{gap.error_type}"
                        f"（尝试 {gap.attempts} 次，最近 "
                        f"{to_beijing_iso(gap.last_seen_at)}）"
                    ),
                )
            )
        for alert in alerts:
            logger.warning("盘后数据新鲜度告警：%s", alert.message)
        if not alerts:
            logger.info(
                "盘后数据新鲜度检查通过：%d 张表 + %d 个时点任务都齐最近交易日",
                len(report.tables),
                len(report.schedule),
            )
        # 按严重程度排，fail 在前，便于后台任务页直接看第一条
        alerts.sort(key=lambda item: 0 if item.severity == "fail" else 1)
        # 只有 fail 才触达 owner/管理员；warn 仅留在返回值与日志里（看板可见），不打扰人。
        fails = [alert for alert in alerts if alert.severity == "fail"]
        if fails and self._publisher is not None:
            await self._publish_fail_summary(self._publisher, report, alerts, fails)
        return {
            "as_of": to_beijing_iso(report.as_of),
            "latest_trade_date": report.latest_trade_date.isoformat(),
            "ok": not alerts,
            "alert_count": len(alerts),
            "summary": report.summary,
            "source_gaps": [gap.to_payload() for gap in report.source_gaps],
            "alerts": [alert.to_payload() for alert in alerts],
        }


__all__ = [
    "CheckDataFreshness",
    "DataHealthPort",
    "FreshnessAlert",
    "FreshnessEventPublisher",
]
