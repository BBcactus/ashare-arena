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
        # 触发引擎心跳（执行链 S1）：armed 数、本轮触发/阻断、最近错误。
        triggers = health.get("triggers")
        trigger_state: str | None = None
        if isinstance(triggers, dict):
            trigger_state = str(triggers.get("state") or "never")
            last_ok = triggers.get("last_ok_at")
            metrics["trigger_engine"] = {
                "state": trigger_state,
                "armed": triggers.get("armed", 0),
                "fired": triggers.get("fired", 0),
                "blocked": triggers.get("blocked", 0),
                "errors": triggers.get("errors", 0),
                "last_error": triggers.get("last_error"),
                "finished_at": to_beijing_iso(triggers["finished_at"])
                if isinstance(triggers.get("finished_at"), datetime)
                else triggers.get("finished_at"),
                # §5.12 风险第 1 行：引擎连续异常时 armed 保护会静默失效，
                # stale=true 表示「带 protect 的新 BUY 已被拒」。
                "stale": bool(triggers.get("stale")),
                "last_ok_at": to_beijing_iso(last_ok)
                if isinstance(last_ok, datetime)
                else last_ok,
                "last_ok_age_seconds": triggers.get("last_ok_age_seconds"),
                "stale_threshold_seconds": triggers.get("stale_threshold_seconds"),
            }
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
        if isinstance(triggers, dict) and triggers.get("stale"):
            # 引擎连续 >2 个周期没成功：保护单不再可信，带 protect 的新 BUY 已被拒。
            age_seconds = triggers.get("last_ok_age_seconds")
            detail = "触发引擎已失效（stale），带保护的委托会被拒"
            if isinstance(age_seconds, (int, float)):
                detail += f"：距上次成功 {float(age_seconds):.0f}s"
            return CheckResult(
                name=self.name,
                label=self.label,
                status="warn",
                detail=detail,
                metrics=metrics,
            )
        if trigger_state == "error":
            # 撮合正常但触发引擎本轮失败：保护承诺已不可信，必须黄灯。
            error = str((triggers or {}).get("last_error") or "").strip()
            detail = "触发引擎最近一轮失败"
            if error:
                detail += f"：{error[:120]}"
            return CheckResult(
                name=self.name,
                label=self.label,
                status="warn",
                detail=detail,
                metrics=metrics,
            )
        detail = f"最近一轮撮合在 {age_hours * 60:.0f} 分钟前"
        if isinstance(triggers, dict):
            detail += f"；保护单 armed {triggers.get('armed', 0)} 条"
        return CheckResult(
            name=self.name,
            label=self.label,
            status="ok",
            detail=detail,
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
