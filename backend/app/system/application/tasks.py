"""任务管理用例（`docs/admin-console.md` §3.8 前半）。

五个用例 + 一个进程内开关：

- `ListTasks`        调度器 + 撮合循环的任务全集（kind / schedule / enabled / next_run / 最近一次）
- `RunTask`          立即执行（daily/interval 走 `DataScheduler.run_now`，matcher 走 `run_once`）
- `PauseTask` / `ResumeTask`
                     写配置 `task.<slug>.enabled`（复用 `SetConfig`：乐观锁 + 审计），
                     并即时更新进程内 `TaskSwitch`（暂停只停后续轮次，不打断在跑的一轮）
- `ListTaskHistory`  `task_run` 按任务筛选 + 服务端分页

边界：本层不碰 SQLAlchemy；任务清单不在代码里另抄一份，读的是调度器/撮合的运行时注册表。
"""
from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date, datetime, time
from typing import Any, Protocol

from app.shared.audit.records import AuditRecord
from app.shared.kernel.errors import NotFound
from app.shared.kernel.time import now_cn
from app.system.application.config import ConfigRepositoryPort, SetConfig
from app.system.domain.config import SCOPE_GLOBAL
from app.system.domain.task import (
    AUDIT_PAUSE_ACTION,
    AUDIT_RESUME_ACTION,
    AUDIT_RUN_ACTION,
    AUDIT_SUBJECT_TYPE,
    CONFIG_DESCRIPTION,
    KIND_DAILY,
    KIND_INTERVAL,
    KIND_MATCHER,
    MATCHER_DEFAULT_INTERVAL_SECONDS,
    MATCHER_TASK_NAME,
    TaskRunReaderPort,
    TaskView,
    config_key,
    config_slug,
    next_run_at,
    schedule_label,
    slug_of_config_key,
)

AUDIT_RESULT_LIMIT = 400
LAST_FIELDS = (
    "state",
    "trigger",
    "started_at",
    "finished_at",
    "duration_ms",
    "result",
    "error",
    "last_success_at",
)


class TaskSchedulerPort(Protocol):
    """`DataScheduler` 中本层需要的部分（任务表 / 健康 / 开关 / 手动触发）。"""

    def status(self) -> dict[str, Any]: ...

    def health(self) -> dict[str, dict[str, Any]]: ...

    def enabled(self, name: str) -> bool: ...

    def resume_interval(self, name: str) -> None: ...

    async def run_now(self, name: str) -> dict[str, Any]: ...


class MatcherTaskPort(Protocol):
    """`OrderMatcher` 中本层需要的部分（3s 撮合循环也是一个任务）。"""

    def status(self) -> dict[str, Any]: ...

    def health(self) -> dict[str, Any]: ...

    def enabled(self) -> bool: ...

    def set_enabled(self, enabled: bool) -> None: ...

    async def trigger(self) -> dict[str, Any]: ...


class TaskSwitch:
    """进程内任务开关（启动时从 `config` 表灌一次，暂停/恢复后即时更新）。

    与 `CollectionSwitch` 同一套路：调度器每个 tick 读这里，不自己查配置表。
    直接改 `/admin/config` 里的 `task.*.enabled` 需要重启才生效（与本项目既有开关一致）。
    """

    def __init__(self) -> None:
        self._enabled: dict[str, bool] = {}

    @classmethod
    def from_entries(cls, entries: list[Any]) -> TaskSwitch:
        switch = cls()
        for entry in entries:
            slug = slug_of_config_key(str(getattr(entry, "key", "")))
            if slug is None:
                continue
            value = getattr(entry, "value", None)
            if isinstance(value, bool):
                switch._enabled[slug] = value
        return switch

    def enabled(self, name: str) -> bool:
        return self._enabled.get(config_slug(name), True)

    def set(self, name: str, enabled: bool) -> None:
        self._enabled[config_slug(name)] = bool(enabled)


def _parse_time(value: Any) -> time | None:
    if isinstance(value, time):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        return time.fromisoformat(value)
    except ValueError:
        return None


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _last_payload(health: dict[str, Any] | None) -> dict[str, Any] | None:
    if not health:
        return None
    return {key: health.get(key) for key in LAST_FIELDS}


def _short(value: Any) -> Any:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = value if isinstance(value, str) else json.dumps(
        value, ensure_ascii=False, default=str
    )
    return text if len(text) <= AUDIT_RESULT_LIMIT else f"{text[:AUDIT_RESULT_LIMIT]}…"


def _kind_of(scheduler: TaskSchedulerPort, matcher: MatcherTaskPort, name: str) -> str:
    """任务名 → kind；未注册抛 NotFound（与 `run_now` 的语义一致）。"""
    if name == MATCHER_TASK_NAME:
        return KIND_MATCHER
    status = scheduler.status()
    if any(job.get("name") == name for job in status.get("jobs") or []):
        return KIND_DAILY
    if any(job.get("name") == name for job in status.get("interval_jobs") or []):
        return KIND_INTERVAL
    raise NotFound(
        f"未注册的后台任务：{name}",
        code="task.not_found",
        detail={
            "name": name,
            "tasks": [
                job.get("name") for job in status.get("jobs") or []
            ]
            + [job.get("name") for job in status.get("interval_jobs") or []]
            + [MATCHER_TASK_NAME],
        },
    )


class ListTasks:
    """三类任务（daily / interval / matcher）的统一视图。"""

    def __init__(
        self,
        scheduler: TaskSchedulerPort,
        matcher: MatcherTaskPort,
        *,
        matcher_interval_seconds: float = MATCHER_DEFAULT_INTERVAL_SECONDS,
        is_trading_day: Callable[[date], bool] | None = None,
    ) -> None:
        self._scheduler = scheduler
        self._matcher = matcher
        self._matcher_interval = matcher_interval_seconds
        self._is_trading_day = is_trading_day

    def execute(self, *, now: datetime | None = None) -> dict[str, Any]:
        moment = now or now_cn()
        status = self._scheduler.status()
        health = self._scheduler.health()
        running = set(status.get("running") or [])
        items: list[dict[str, Any]] = []

        for job in status.get("jobs") or []:
            name = str(job.get("name") or "")
            at = _parse_time(job.get("at"))
            weekly = bool(job.get("weekly"))
            week_done = bool(job.get("week_done"))
            trading_day_only = bool(job.get("trading_day_only", True))
            # 启动恢复完成前调度器报 false：此时尝试账本还不可信，next_run 不能按
            # 「今天一次没试过」算出一个错误时点（页面显示「—」）。
            weekly_ready = job.get("weekly_history_ready")
            attempts = [
                parsed
                for raw in job.get("weekly_attempts") or []
                if (parsed := _parse_datetime(raw)) is not None
            ]
            last = _last_payload(health.get(name))
            next_run = (
                None
                if weekly and weekly_ready is False
                else next_run_at(
                    KIND_DAILY,
                    now=moment,
                    at=at,
                    is_trading_day=self._is_trading_day,
                    weekly=weekly,
                    week_done=week_done,
                    weekly_attempts=attempts,
                    trading_day_only=trading_day_only,
                )
            )
            items.append(
                TaskView(
                    name=name,
                    kind=KIND_DAILY,
                    schedule=schedule_label(KIND_DAILY, at=at),
                    enabled=self._scheduler.enabled(name),
                    running=name in running,
                    next_run=next_run,
                    weekly_history_ready=(weekly_ready if weekly else None),
                    trading_day_only=trading_day_only,
                    last=last,
                ).to_payload()
            )

        for job in status.get("interval_jobs") or []:
            name = str(job.get("name") or "")
            seconds = float(job.get("seconds") or 0)
            last = _last_payload(health.get(name))
            items.append(
                TaskView(
                    name=name,
                    kind=KIND_INTERVAL,
                    schedule=schedule_label(KIND_INTERVAL, interval_seconds=seconds),
                    enabled=self._scheduler.enabled(name),
                    running=name in running,
                    next_run=next_run_at(
                        KIND_INTERVAL,
                        now=moment,
                        interval_seconds=seconds,
                        last_started_at=_parse_datetime((last or {}).get("started_at")),
                    ),
                    last=last,
                ).to_payload()
            )

        matcher_status = self._matcher.status()
        matcher_last = _last_payload(self._matcher.health())
        matcher_seconds = float(
            matcher_status.get("interval_seconds") or self._matcher_interval
        )
        items.append(
            TaskView(
                name=MATCHER_TASK_NAME,
                kind=KIND_MATCHER,
                schedule=schedule_label(KIND_MATCHER, interval_seconds=matcher_seconds),
                enabled=self._matcher.enabled(),
                running=bool(matcher_status.get("running")),
                next_run=next_run_at(
                    KIND_MATCHER,
                    now=moment,
                    interval_seconds=matcher_seconds,
                    last_started_at=_parse_datetime((matcher_last or {}).get("started_at")),
                ),
                last=matcher_last,
            ).to_payload()
        )

        return {
            "items": items,
            "server_time": status.get("server_time") or moment.isoformat(),
        }


class RunTask:
    """立即执行一次：daily/interval 复用调度器的 `run_now`，matcher 走 `run_once`。"""

    def __init__(
        self,
        repo: ConfigRepositoryPort,
        scheduler: TaskSchedulerPort,
        matcher: MatcherTaskPort,
    ) -> None:
        self._repo = repo
        self._scheduler = scheduler
        self._matcher = matcher

    async def execute(
        self, name: str, *, actor_id: str, actor_name: str
    ) -> dict[str, Any]:
        kind = _kind_of(self._scheduler, self._matcher, name)
        # NotFound / Conflict 直接上抛（未注册 / 正在跑），不写「已触发」审计
        if kind == KIND_MATCHER:
            outcome = await self._matcher.trigger()
        else:
            outcome = await self._scheduler.run_now(name)
        ok = bool(outcome.get("ok"))
        await self._repo.add_audit(
            AuditRecord(
                actor_type="admin",
                actor_id=actor_id,
                action=AUDIT_RUN_ACTION,
                subject_type=AUDIT_SUBJECT_TYPE,
                subject_id=name,
                result="success" if ok else "failed",
                detail={
                    "name": name,
                    "kind": kind,
                    "trigger": "manual",
                    "duration_ms": outcome.get("duration_ms"),
                    "ok": ok,
                    "error": _short(outcome.get("error")),
                    "result": _short(outcome.get("result")),
                    "by": actor_name,
                },
            )
        )
        await self._repo.commit()
        return {
            "name": name,
            "kind": kind,
            "ok": ok,
            "duration_ms": outcome.get("duration_ms"),
            "result": _short(outcome.get("result")),
            "error": outcome.get("error"),
        }


class SetTaskEnabled:
    """暂停 / 恢复的公共实现：配置中心 + 进程内开关 + 审计。"""

    def __init__(
        self,
        repo: ConfigRepositoryPort,
        scheduler: TaskSchedulerPort,
        matcher: MatcherTaskPort,
        switch: TaskSwitch,
    ) -> None:
        self._repo = repo
        self._scheduler = scheduler
        self._matcher = matcher
        self._switch = switch

    async def execute(
        self,
        name: str,
        *,
        enabled: bool,
        actor_id: str,
        actor_name: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        kind = _kind_of(self._scheduler, self._matcher, name)
        key = config_key(name)
        current = await self._repo.get_entry(key, SCOPE_GLOBAL)
        await SetConfig(self._repo).execute(
            key,
            scope=SCOPE_GLOBAL,
            value=enabled,
            value_type="bool",
            description=CONFIG_DESCRIPTION,
            old_value=current.value if current is not None else None,
            reason=reason or ("后台任务暂停" if not enabled else "后台任务恢复"),
            actor_id=actor_id,
            actor_name=actor_name,
        )
        self._switch.set(name, enabled)
        if kind == KIND_MATCHER:
            self._matcher.set_enabled(enabled)
        elif enabled:
            # 节律任务恢复后从此刻重新计时，不补跑暂停期间欠下的轮次
            self._scheduler.resume_interval(name)
        await self._repo.add_audit(
            AuditRecord(
                actor_type="admin",
                actor_id=actor_id,
                action=AUDIT_RESUME_ACTION if enabled else AUDIT_PAUSE_ACTION,
                subject_type=AUDIT_SUBJECT_TYPE,
                subject_id=name,
                result="success",
                detail={
                    "name": name,
                    "kind": kind,
                    "enabled": enabled,
                    "config_key": key,
                    "reason": reason,
                    "by": actor_name,
                },
            )
        )
        await self._repo.commit()
        return {
            "name": name,
            "kind": kind,
            "enabled": enabled,
            "config_key": key,
        }


class PauseTask(SetTaskEnabled):
    async def execute(  # type: ignore[override]
        self,
        name: str,
        *,
        actor_id: str,
        actor_name: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        return await super().execute(
            name,
            enabled=False,
            actor_id=actor_id,
            actor_name=actor_name,
            reason=reason,
        )


class ResumeTask(SetTaskEnabled):
    async def execute(  # type: ignore[override]
        self,
        name: str,
        *,
        actor_id: str,
        actor_name: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        return await super().execute(
            name,
            enabled=True,
            actor_id=actor_id,
            actor_name=actor_name,
            reason=reason,
        )


class ListTaskHistory:
    """执行历史：按任务筛选 + 服务端分页（`started_at desc`）。"""

    def __init__(self, store: TaskRunReaderPort) -> None:
        self._store = store

    async def execute(
        self,
        *,
        name: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:
        task_name = (name or "").strip() or None
        rows, meta = await self._store.list_runs(
            task_name=task_name, page=page, page_size=page_size
        )
        return {
            "name": task_name,
            "items": [row.to_payload() for row in rows],
            "pagination": meta,
        }
