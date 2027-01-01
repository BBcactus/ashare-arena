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
from collections.abc import Callable, Sequence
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

#: 周更任务本周内重试的退避序列（秒）：30m → 1h → 2h → 4h；用完即当日停止。
#: 放在 domain 是为了让「调度器真实 gate」与「后台 next_run 展示」共用同一份计算，
#: 避免展示值与实际重试时点漂移（`DataScheduler._weekly_retry_wait` 与
#: `next_run_at` 都调 `weekly_retry_backoff`）。
WEEKLY_BACKOFF_SECONDS = (1800.0, 3600.0, 7200.0, 14400.0)
#: 周更任务每天最多尝试次数（含首跑）。失败计数持久化在 task_run 里，重启不清零。
WEEKLY_MAX_ATTEMPTS_PER_DAY = len(WEEKLY_BACKOFF_SECONDS)


def weekly_retry_backoff(
    attempt_count: int,
    backoff_seconds: Sequence[float] = WEEKLY_BACKOFF_SECONDS,
) -> float:
    """今天已尝试 `attempt_count` 次后，距下一次尝试需要的冷却秒数。

    索引口径与调度器 gate 完全一致：第 1 次尝试后用首档（30m），第 4 次用末档（4h）。
    `attempt_count=0` 也按首档（首次尝试不受退避限制，仅供展示兜底）。
    """
    if not backoff_seconds:
        return 0.0
    index = min(max(attempt_count, 1), len(backoff_seconds)) - 1
    return float(backoff_seconds[index])


#: 日任务「当天续排」的退避序列（秒）：2m → 10m → 30m → 1h → 2h。
#: 与 `WEEKLY_BACKOFF_SECONDS` 同形：调度器 gate 与展示共用一份计算。给逐场隔离的
#: 赛事作业用（A2 三轮评审 P3-i）：作业声明 `skipped=fetch_failed` 后 `_done` 不写、
#: 每个 tick 都会重跑——一个确定性毒场会让每 20 秒对全部 running 场重发一整批行情
#: 请求（旧形态循环死在毒场、后面的场根本不取数，反而没有这个放大）。预算与退避把
#: 「当日自愈」和「请求放大」两头都按住。
DAILY_RETRY_BACKOFF_SECONDS = (120.0, 600.0, 1800.0, 3600.0, 7200.0)
#: 启用当日重试预算的日任务，每天最多尝试次数（含首跑）。计数在调度器进程内
#: （同 weekly gate 的实时账），重启当天重新起算——重放的是至多一个预算的全量批次，
#: 不是回到「每 tick 重跑」。
DAILY_RETRY_MAX_ATTEMPTS_PER_DAY = len(DAILY_RETRY_BACKOFF_SECONDS) + 1


def daily_retry_backoff(
    attempt_count: int,
    backoff_seconds: Sequence[float] = DAILY_RETRY_BACKOFF_SECONDS,
) -> float:
    """日任务今天已尝试 `attempt_count` 次后，距下一次尝试需要的冷却秒数。

    索引口径与 `weekly_retry_backoff` 一致：第 1 次尝试后用首档（2m），用完末档。
    """
    if not backoff_seconds:
        return 0.0
    index = min(max(attempt_count, 1), len(backoff_seconds)) - 1
    return float(backoff_seconds[index])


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


def _next_daily_slot(
    start: date,
    at: time,
    now: datetime,
    is_trading_day: Callable[[date], bool] | None,
) -> datetime | None:
    """从 `start` 起找第一个「交易日且晚于 now」的 `at` 时点。"""
    for offset in range(MAX_NEXT_RUN_LOOKAHEAD_DAYS + 1):
        day = start + timedelta(days=offset)
        candidate = datetime.combine(day, at, tzinfo=now.tzinfo)
        if candidate <= now:
            continue
        if is_trading_day is not None and not is_trading_day(day):
            continue
        return candidate
    return None


def _attempts_on(
    attempts: Sequence[datetime] | None,
    day: date,
    tzinfo: Any,
) -> list[datetime]:
    """挑出 `day`（按 `now` 的时区）当天的尝试时刻，naive 值按 `now` 的时区解释。"""
    same_day: list[datetime] = []
    for attempt in attempts or ():
        moment = attempt if attempt.tzinfo is not None else attempt.replace(tzinfo=tzinfo)
        moment = moment.astimezone(tzinfo)
        if moment.date() == day:
            same_day.append(moment)
    return same_day


def next_run_at(
    kind: str,
    *,
    now: datetime,
    at: time | None = None,
    interval_seconds: float | None = None,
    last_started_at: datetime | None = None,
    is_trading_day: Callable[[date], bool] | None = None,
    weekly: bool = False,
    week_done: bool = False,
    weekly_attempts: Sequence[datetime] | None = None,
    backoff_seconds: Sequence[float] = WEEKLY_BACKOFF_SECONDS,
    max_attempts_per_day: int = WEEKLY_MAX_ATTEMPTS_PER_DAY,
    trading_day_only: bool = True,
) -> datetime | None:
    """下一次执行时刻（展示用，允许 null）。

    - daily：**今天是非交易日时一律展示下一个交易日的 `at`**——即使今天的 `at` 还没到，
      这一天也不会被调度器放行（`tick` 只跑 `trading_day_only=False` 的任务），显示今天
      等于展示一个不可执行的时刻；交易日则今天 `at` 未过取今天，已过取下一个交易日。
      日历缺失（`is_trading_day is None`）时无法判断，保守按每天都是交易日显示原值时点；
      `trading_day_only=False`（外盘等跟别人市场日历的任务）不套 A 股日历：今天 `at`
      未过显示今天，已过显示下一自然日；
    - weekly：本周**尚无成功记录**时，展示值复用调度器 gate 的同一套计算——
      今天已尝试 N 次 → `最后一次尝试的 started_at + 第 N 档退避`
      （`weekly_retry_backoff`，30m→1h→2h→4h）；今天已达上限（N ≥ 4）→
      下一个交易日的 `at`。本周已成功则跳到下周（完成标记优先于日历口径；
      `trading_day_only=False` 时按下周自然周一，不套 A 股交易日）；
    - interval / matcher：上次开始 + 间隔；从未跑过返回 None（页面显示「待跑」）。
    """
    if kind == KIND_DAILY:
        if at is None:
            return None
        if weekly and week_done:
            # 本周已成功（完成标记优先于日历口径）：跳到下周。
            # 只跟 A 股日历的任务取下周第一个交易日；`trading_day_only=False` 的任务
            # 每个自然日都运行，按自然周周一展示即可，不能被 A 股假日推后。
            start = now.date() + timedelta(days=7 - now.date().weekday())
            if not trading_day_only:
                return datetime.combine(start, at, tzinfo=now.tzinfo)
            return _next_daily_slot(start, at, now, is_trading_day)
        if (
            trading_day_only
            and is_trading_day is not None
            and not is_trading_day(now.date())
        ):
            # 非交易日 gate 根本不放行日任务（`tick` 只跑 trading_day_only=False 的
            # 任务）。**所有 daily 任务**（不只 weekly）都必须展示下一个交易日的 `at`：
            # 今天的 `at` 即使还没到也不是可执行时刻。无日历时上面判断不成立，退回
            # 原值（按每天都是交易日），这是保守的尽力值。
            return _next_daily_slot(now.date() + timedelta(days=1), at, now, is_trading_day)
        if weekly:
            attempts = _attempts_on(weekly_attempts, now.date(), now.tzinfo)
            if len(attempts) >= max_attempts_per_day:
                # 今天次数用尽：gate 当天不会再放行，展示下一个可执行的时点。
                if not trading_day_only:
                    return datetime.combine(
                        now.date() + timedelta(days=1), at, tzinfo=now.tzinfo
                    )
                return _next_daily_slot(
                    now.date() + timedelta(days=1), at, now, is_trading_day
                )
            if attempts:
                # 与 gate 一致：最后一次尝试的**开始时刻** + 当天第 N 档退避。
                retry_at = max(attempts) + timedelta(
                    seconds=weekly_retry_backoff(len(attempts), backoff_seconds)
                )
                # 退避可能早于今天的 `at`（例如 at 前手动触发过一次）：调度器 tick
                # 在 `at` 之前不会放行，展示值必须等 `at`，否则显示一个永不启动的时刻。
                today_slot = datetime.combine(now.date(), at, tzinfo=now.tzinfo)
                if today_slot > now:
                    return max(retry_at, today_slot)
                return retry_at
            if weekly_attempts is not None:
                # 今天 0 次尝试：只要今天的 `at` 已过，gate 下一 tick 就会放行。
                # 展示值必须与 gate 一致（返回 now），不能显示下一交易日。
                today_slot = datetime.combine(now.date(), at, tzinfo=now.tzinfo)
                if today_slot <= now:
                    return now
        if not trading_day_only:
            # 外盘在 A 股休市日也运行：展示值只按自然日走，不能用 A 股交易日历推后，
            # 否则周末会显示一个并不适用的「下周一」。
            today_slot = datetime.combine(now.date(), at, tzinfo=now.tzinfo)
            if today_slot > now:
                return today_slot
            return datetime.combine(
                now.date() + timedelta(days=1), at, tzinfo=now.tzinfo
            )
        return _next_daily_slot(now.date(), at, now, is_trading_day)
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
    #: 周更任务：`task_run` 的尝试/成功状态是否已恢复。False = next_run 暂不可信（null）；
    #: None = 非周更任务（字段不适用）。
    weekly_history_ready: bool | None = None
    #: False = 非 A 股交易日也运行（外盘）；展示层不套「下一个 A 股交易日」规则。
    trading_day_only: bool = True
    last: dict[str, Any] | None = field(default=None)

    def to_payload(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "schedule": self.schedule,
            "enabled": self.enabled,
            "running": self.running,
            "next_run": to_beijing_iso(self.next_run) if self.next_run else None,
            "weekly_history_ready": self.weekly_history_ready,
            "trading_day_only": self.trading_day_only,
            "last": dict(self.last) if self.last else None,
        }


class TaskRunReaderPort(Protocol):
    """执行历史读取（后台「执行历史」标签页）。"""

    async def list_runs(
        self, *, task_name: str | None, page: int, page_size: int
    ) -> tuple[list[TaskRunRecord], dict[str, int]]: ...
