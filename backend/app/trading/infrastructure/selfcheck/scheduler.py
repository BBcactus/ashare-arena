"""调度器探针：采集 / 定时任务的最近一轮有没有报错。

和采集探针分工：采集看「掉队」（没跑），这里看「跑了但失败」（error）。
"""

from __future__ import annotations

from typing import Any, Protocol

from app.trading.domain.selfcheck import CheckResult

# 后台只展示前几个出错任务；全列出来会把一条 detail 撑成一页。
SCHEDULER_ERROR_NAME_LIMIT = 5


class TaskSchedulerHealthPort(Protocol):
    def status(self) -> dict[str, Any]: ...

    def health(self) -> dict[str, dict[str, Any]]: ...


class SchedulerSelfCheck:
    """最近一轮 0 次 error → ok；有 error 或被关掉 → warn；查询抛异常 → fail。"""

    name = "scheduler"
    label = "调度器"

    def __init__(self, scheduler: TaskSchedulerHealthPort | None) -> None:
        self._scheduler = scheduler

    async def run(self) -> CheckResult:
        if self._scheduler is None:
            return CheckResult(
                name=self.name,
                label=self.label,
                status="fail",
                detail="调度器未装配，无法检查任务调度",
            )
        try:
            status = self._scheduler.status()
            health = self._scheduler.health()
        except Exception as exc:  # noqa: BLE001 - 状态/健康查询失败归到「调度器不可用」
            return CheckResult(
                name=self.name,
                label=self.label,
                status="fail",
                detail=f"调度器状态查询失败（{type(exc).__name__}）",
            )

        errored = [
            str(name)
            for name, entry in health.items()
            if str(entry.get("state") or "") == "error"
        ]
        metrics = {
            "tracked_jobs": len(health),
            "errors": len(errored),
            "enabled": bool(status.get("enabled")),
        }
        if not status.get("enabled"):
            return CheckResult(
                name=self.name,
                label=self.label,
                status="warn",
                detail="调度器已被关闭，定时任务不会运行",
                metrics=metrics,
            )
        if errored:
            names = "、".join(errored[:SCHEDULER_ERROR_NAME_LIMIT])
            if len(errored) > SCHEDULER_ERROR_NAME_LIMIT:
                names += "…"
            return CheckResult(
                name=self.name,
                label=self.label,
                status="warn",
                detail=f"{len(errored)} 个任务最近一轮报错：{names}",
                metrics=metrics,
            )
        return CheckResult(
            name=self.name,
            label=self.label,
            status="ok",
            detail=f"{len(health)} 个任务最近一轮都正常",
            metrics=metrics,
        )
