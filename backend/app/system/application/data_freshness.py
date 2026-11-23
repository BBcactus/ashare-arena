"""盘后数据新鲜度守卫：每天收盘后把「哪张表还停在旧交易日」自己报出来。

判定与措辞全部复用数据健康看板（`GetDataHealth` + `system/domain/data_health.py`），
本模块只回答两件事：**什么时候跑**（由调度器在交易日收盘后触发）和**怎么留痕**
（结论进 task_run 的 result，后台任务页可见；每张异常表再打一条 warning 日志）。

为什么要有这一层：看板是「人打开才看」的静态页；采集任务每天记 ok、库里却没进新数据时，
不主动跑一遍新鲜度检查，问题就只能等用户发现页面停在旧日期（2026-11-23 板块资金流
停在 11-20 就是这样暴露的）。

口径是**全部 23 张表**，不做白名单：pool_flow / market_intraday / margin_north_daily /
overseas_kline 这类目前没有日更生产者的表也是真实缺口，藏起来只会让看板「看起来很健康」。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol

from app.shared.kernel.time import to_beijing_iso
from app.system.domain.data_health import (
    STATUS_SEVERITY,
    DataHealthReport,
    HealthSeverity,
    freshness_message,
)

logger = logging.getLogger(__name__)


class DataHealthPort(Protocol):
    """只用到 `GetDataHealth.execute()` 这一步，测试可注入假报告。"""

    async def execute(self) -> DataHealthReport: ...


@dataclass(frozen=True, slots=True)
class FreshnessAlert:
    table: str
    status: str
    severity: HealthSeverity
    latest: str | None
    expected: str | None
    lag_days: int | None
    message: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "status": self.status,
            "severity": self.severity,
            "latest": self.latest,
            "expected": self.expected,
            "lag_days": self.lag_days,
            "message": self.message,
        }


class CheckDataFreshness:
    """跑一遍健康报告，把非 ok 的表折成告警清单。"""

    def __init__(self, health: DataHealthPort) -> None:
        self._health = health

    async def execute(self) -> dict[str, Any]:
        report = await self._health.execute()
        alerts: list[FreshnessAlert] = []
        for table in report.tables:
            if table.status == "ok":
                continue
            alerts.append(
                FreshnessAlert(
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
        for alert in alerts:
            logger.warning("盘后数据新鲜度告警：%s", alert.message)
        if not alerts:
            logger.info(
                "盘后数据新鲜度检查通过：%d 张表都齐最近交易日", len(report.tables)
            )
        # 按严重程度排，fail 在前，便于后台任务页直接看第一条
        alerts.sort(key=lambda item: 0 if item.severity == "fail" else 1)
        return {
            "as_of": to_beijing_iso(report.as_of),
            "latest_trade_date": report.latest_trade_date.isoformat(),
            "ok": not alerts,
            "alert_count": len(alerts),
            "summary": report.summary,
            "alerts": [alert.to_payload() for alert in alerts],
        }


__all__ = ["CheckDataFreshness", "DataHealthPort", "FreshnessAlert"]
