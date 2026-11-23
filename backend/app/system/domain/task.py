"""后台任务管理（`docs/admin-console.md` §3.8）：任务视图 / next_run / 暂停语义。

口径：
- 任务全集来自 `DataScheduler` 与 `OrderMatcher` 的**运行时注册表**，本模块不另立清单，
  避免代码里多一份会漂移的任务表；
- 暂停 = 配置 `task.<slug>.enabled=false`。任务名允许 `:`（`seal:10:00`）与 `-`
  （`sector-flow`），而配置键只允许 `[a-z0-9_]`，故键片段走 `config_slug()` 归一
  （任务名是代码常量，归一后的碰撞由单测兜底）；
- `task_run` 是 append-only 执行历史：只有 running→ok/error 的状态迁移，不删不改；
- `next_run` 只是「尽力而为」的展示值：日历不可用 / 从未跑过 / 间隔任务缺上次时间时允许 null。

纯业务：不 import 任何框架、不碰 SQLAlchemy。
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Protocol

from app.shared.kernel.task_run import (  # noqa: F401  (re-export：本领域对外的任务契约)
    MATCHER_TASK_NAME,
    RUN_ERROR,
    RUN_OK,
    RUN_RUNNING,
    RUN_STATUSES,
    TRIGGER_MANUAL,
    TRIGGER_SCHEDULE,
    TRIGGERS,
    TaskRunWriterPort,
)
from app.shared.kernel.time import to_beijing_iso

# 权限点（已由 20261120_b7c1d2e3f4a5_admin_auth 种子，本片不新增）
READ_PERMISSION = "task:job:read"
RUN_PERMISSION = "task:job:run"
PAUSE_PERMISSION = "task:job:pause"

# 审计动作（`docs/observability.md`：写操作一律落审计）
AUDIT_RUN_ACTION = "task.run"
AUDIT_PAUSE_ACTION = "task.pause"
AUDIT_RESUME_ACTION = "task.resume"
AUDIT_SUBJECT_TYPE = "task"

CONFIG_GROUP = "task"
CONFIG_DESCRIPTION = "后台任务开关（false = 调度器跳过该任务的后续轮次）"

MATCHER_DEFAULT_INTERVAL_SECONDS = 3.0

KIND_DAILY = "daily"
KIND_INTERVAL = "interval"
KIND_MATCHER = "matcher"
KINDS = (KIND_DAILY, KIND_INTERVAL, KIND_MATCHER)

# 「下一个交易日」最多往后看多少天（春节等长假也够）
MAX_NEXT_RUN_LOOKAHEAD_DAYS = 30

_SLUG_RE = re.compile(r"[^a-z0-9_]+")


def config_slug(name: str) -> str:
    """任务名 → 配置键片段（`seal:10:00` → `seal_10_00`，`sector-flow` → `sector_flow`）。"""
    slug = _SLUG_RE.sub("_", name.strip().lower()).strip("_")
    if not slug:
        raise ValueError(f"任务名无法转成配置键：{name!r}")
    return slug


def config_key(name: str) -> str:
    """暂停开关的配置键：`task.<slug>.enabled`。"""
    return f"{CONFIG_GROUP}.{config_slug(name)}.enabled"


def slug_of_config_key(key: str) -> str | None:
    """`task.<slug>.enabled` → `<slug>`；不是任务开关返回 None。"""
    prefix = f"{CONFIG_GROUP}."
    suffix = ".enabled"
    if not key.startswith(prefix) or not key.endswith(suffix):
        return None
    slug = key[len(prefix) : -len(suffix)]
    return slug or None


def schedule_label(
    kind: str,
    *,
    at: time | None = None,
    interval_seconds: float | None = None,
) -> str:
    """任务表的 schedule 列文案：daily=`HH:MM`，interval/matcher=`every 30s`。"""
    if kind == KIND_DAILY:
        return at.strftime("%H:%M") if at is not None else "—"
    if interval_seconds is None:
        return "—"
    return f"every {_seconds_label(interval_seconds)}s"


def _seconds_label(seconds: float) -> str:
    return str(int(seconds)) if float(seconds).is_integer() else f"{seconds:g}"


def next_run_at(
    kind: str,
    *,
    now: datetime,
    at: time | None = None,
    interval_seconds: float | None = None,
    last_started_at: datetime | None = None,
    is_trading_day: Callable[[date], bool] | None = None,
) -> datetime | None:
    """下一次执行时刻（展示用，允许 null）。

    - daily：今天 `at` 还没到且今天是交易日 → 今天；否则沿 `is_trading_day` 往后找，
      日历缺失（`is_trading_day is None`）时按每天都是交易日；
    - interval / matcher：上次开始 + 间隔；从未跑过返回 None（页面显示「待跑」）。
    """
    if kind == KIND_DAILY:
        if at is None:
            return None
        for offset in range(MAX_NEXT_RUN_LOOKAHEAD_DAYS + 1):
            day = now.date() + timedelta(days=offset)
            candidate = datetime.combine(day, at, tzinfo=now.tzinfo)
            if candidate <= now:
                continue
            if is_trading_day is not None and not is_trading_day(day):
                continue
            return candidate
        return None
    if kind not in (KIND_INTERVAL, KIND_MATCHER):
        return None
    if interval_seconds is None or last_started_at is None:
        return None
    base = last_started_at
    if base.tzinfo is None:
        base = base.replace(tzinfo=now.tzinfo)
    return base + timedelta(seconds=float(interval_seconds))


@dataclass(frozen=True)
class TaskRunRecord:
    """一行 `task_run`（执行历史）。`id` 未落库时为 None。"""

    task_name: str
    status: str
    trigger: str
    started_at: datetime
    id: int | None = None
    finished_at: datetime | None = None
    duration_ms: int | None = None
    result: dict[str, Any] | None = None
    error: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task_name": self.task_name,
            "status": self.status,
            "trigger": self.trigger,
            "started_at": to_beijing_iso(self.started_at),
            "finished_at": to_beijing_iso(self.finished_at) if self.finished_at else None,
            "duration_ms": self.duration_ms,
            "result": self.result,
            "error": self.error,
        }


@dataclass(frozen=True)
class TaskView:
    """任务表一行（运行时状态 + 最近一次健康记录）。"""

    name: str
    kind: str
    schedule: str
    enabled: bool
    running: bool
    next_run: datetime | None = None
    last: dict[str, Any] | None = field(default=None)

    def to_payload(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "schedule": self.schedule,
            "enabled": self.enabled,
            "running": self.running,
            "next_run": to_beijing_iso(self.next_run) if self.next_run else None,
            "last": dict(self.last) if self.last else None,
        }


class TaskRunReaderPort(Protocol):
    """执行历史读取（后台「执行历史」标签页）。"""

    async def list_runs(
        self, *, task_name: str | None, page: int, page_size: int
    ) -> tuple[list[TaskRunRecord], dict[str, int]]: ...
