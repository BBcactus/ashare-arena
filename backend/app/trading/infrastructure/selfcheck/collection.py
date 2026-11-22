"""采集链路探针：周期采集任务是不是还在按自己的间隔跑。

复用 `DataScheduler.status()/health()`：不新查库、不触发采集（自检只读）。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol

from app.shared.kernel.time import now_cn
from app.trading.domain.selfcheck import CheckResult, CheckStatus

# 允许丢一拍（间隔本身有抖动、上一轮可能正在跑），所以用 2 倍间隔做「掉队」线。
STALE_INTERVAL_MULTIPLE = 2.0
# 1–2 个端点掉队通常是单个数据源的问题（降级链能补）；3 个以上说明整条链路没起来。
STALE_WARN_COUNT = 2
STALE_FAIL_COUNT = 3


class SchedulerHealthPort(Protocol):
    def status(self) -> dict[str, Any]: ...

    def health(self) -> dict[str, dict[str, Any]]: ...


class CollectionSelfCheck:
    """没有掉队 → ok；1–2 个掉队 → warn；≥3 个 → fail。"""

    name = "collection"
    label = "采集链路"

    def __init__(
        self,
        scheduler: SchedulerHealthPort | None,
        *,
        now: Callable[[], datetime] = now_cn,
    ) -> None:
        self._scheduler = scheduler
        self._now = now

    async def run(self) -> CheckResult:
        if self._scheduler is None:
            return CheckResult(
                name=self.name,
                label=self.label,
                status="fail",
                detail="调度器未装配，无法检查采集链路",
            )
        try:
            status = self._scheduler.status()
            health = self._scheduler.health()
        except Exception as exc:  # noqa: BLE001 - 健康查询失败归到「调度器不可用」
            return CheckResult(
                name=self.name,
                label=self.label,
                status="fail",
                detail=f"调度器健康查询失败（{type(exc).__name__}）",
            )

        now = self._now()
        stale: list[str] = []
        jobs = 0
        for job in status.get("interval_jobs") or []:
            name = str(job.get("name") or "")
            seconds = float(job.get("seconds") or 0)
            if not name or seconds <= 0:
                continue
            jobs += 1
            last = _last_run(health.get(name))
            if last is None or (now - last).total_seconds() > seconds * STALE_INTERVAL_MULTIPLE:
                stale.append(name)

        status_value, detail = _evaluate(jobs=jobs, stale=stale)
        return CheckResult(
            name=self.name,
            label=self.label,
            status=status_value,
            detail=detail,
            metrics={
                "interval_jobs": jobs,
                "stale_jobs": len(stale),
                "stale_names": stale,
                "scheduler_enabled": bool(status.get("enabled")),
            },
        )


def _evaluate(*, jobs: int, stale: list[str]) -> tuple[CheckStatus, str]:
    if not stale:
        return "ok", f"{jobs} 个周期采集任务都在按间隔运行"
    names = "、".join(stale[:5]) + ("…" if len(stale) > 5 else "")
    detail = (
        f"{len(stale)}/{jobs} 个周期任务超过 {STALE_INTERVAL_MULTIPLE:g}×间隔未运行：{names}"
    )
    if len(stale) >= STALE_FAIL_COUNT:
        return "fail", detail
    return "warn", detail


def _last_run(entry: dict[str, Any] | None) -> datetime | None:
    """最近一次「开始或结束」都算跑过；只有 success 会把正在跑的任务误判成掉队。"""
    if not entry:
        return None
    for key in ("finished_at", "started_at", "last_success_at"):
        value = _parse_datetime(entry.get(key))
        if value is not None:
            return value
    return None


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=now_cn().tzinfo)
