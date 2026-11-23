"""撮合探针：撮合循环最近一轮跑没跑、是不是还在跑。

读 `OrderMatcher.health()`（进程内最近一次结果），不触发撮合。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol

from app.shared.kernel.time import now_cn, to_beijing_iso
from app.trading.domain.selfcheck import CheckResult

# 撮合每 3 秒一轮；整整一天没有任何一轮，说明循环根本没启动（或停了很久）。
MATCHING_STALE_HOURS = 24


class MatcherHealthPort(Protocol):
    def health(self) -> dict[str, Any]: ...


class MatchingSelfCheck:
    """24h 内跑过 → ok；从没跑过或超过 24h → warn；`health()` 抛异常 → fail。"""

    name = "matching"
    label = "撮合"

    def __init__(
        self,
        matcher: MatcherHealthPort | None,
        *,
        now: Callable[[], datetime] = now_cn,
    ) -> None:
        self._matcher = matcher
        self._now = now

    async def run(self) -> CheckResult:
        if self._matcher is None:
            return CheckResult(
                name=self.name,
                label=self.label,
                status="fail",
                detail="撮合器未装配，无法检查撮合链路",
            )
        try:
            health = self._matcher.health()
        except Exception as exc:  # noqa: BLE001 - 健康查询失败归到「撮合不可用」
            return CheckResult(
                name=self.name,
                label=self.label,
                status="fail",
                detail=f"撮合健康查询失败（{type(exc).__name__}）",
            )

        state = str(health.get("state") or "never")
        last = _parse_datetime(health.get("finished_at")) or _parse_datetime(
            health.get("started_at")
        )
        metrics: dict[str, Any] = {"state": state, "running": state == "running"}
        if last is not None:
            metrics["last_run_at"] = to_beijing_iso(last)
            metrics["age_minutes"] = max(0, round((self._now() - last).total_seconds() / 60))

        if last is None:
            return CheckResult(
                name=self.name,
                label=self.label,
                status="warn",
                detail="还没有跑过一轮撮合",
                metrics=metrics,
            )
        age_hours = (self._now() - last).total_seconds() / 3600
        if age_hours > MATCHING_STALE_HOURS:
            return CheckResult(
                name=self.name,
                label=self.label,
                status="warn",
                detail=f"最近一轮撮合在 {age_hours:.0f} 小时前（>{MATCHING_STALE_HOURS}h）",
                metrics=metrics,
            )
        if state == "error":
            # 活着但最近一轮失败：不算「链路断了」，但也不该报绿。
            error = str(health.get("error") or "").strip()
            detail = "最近一轮撮合失败"
            if error:
                detail += f"：{error[:120]}"
            return CheckResult(
                name=self.name,
                label=self.label,
                status="warn",
                detail=detail,
                metrics=metrics,
            )
        return CheckResult(
            name=self.name,
            label=self.label,
            status="ok",
            detail=f"最近一轮撮合在 {age_hours * 60:.0f} 分钟前",
            metrics=metrics,
        )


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
