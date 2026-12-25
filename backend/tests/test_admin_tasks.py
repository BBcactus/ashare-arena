"""后台任务管理单测（`docs/admin-console.md` §3.8 前半）。

不连库不联网：调度器/撮合/配置表都有内存替身，`task_run` 只有一个内存 store。
覆盖最容易回归的口径：
1) 任务表必须同时含 daily / interval / matcher 三类，并带 enabled/next_run；
2) 立即执行走调度器 `run_now` / 撮合 `run_once`，未注册 404、在跑 409；
3) 暂停落 `task.<slug>.enabled`，且调度器 `enabled()` 真的认它（不是只改页面）；
4) 历史写入先 running 后 ok/error（同一行），写库失败不拖垮任务；
5) 执行/暂停/恢复都落审计。
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Any

import pytest

from app.core.config import settings
from app.shared.audit.records import AuditRecord
from app.shared.kernel.errors import Conflict, NotFound
from app.shared.kernel.time import CN_TZ
from app.system.application.scheduler import DataScheduler, Job
from app.system.application.tasks import (
    ListTaskHistory,
    ListTasks,
    PauseTask,
    ResumeTask,
    RunTask,
    TaskSwitch,
)
from app.system.domain.config import SCOPE_GLOBAL, ConfigEntry, infer_value_type
from app.system.domain.task import (
    AUDIT_PAUSE_ACTION,
    AUDIT_RESUME_ACTION,
    AUDIT_RUN_ACTION,
    KIND_DAILY,
    KIND_INTERVAL,
    KIND_MATCHER,
    TaskRunRecord,
    config_key,
    config_slug,
    next_run_at,
)
from app.system.infrastructure.task_run_repository import SqlTaskRunRecorder
from app.trading.application.matching import OrderMatcher

ACTOR_ID = "admin-user-1"
ACTOR_NAME = "admin:alice"


# -- 测试替身 -------------------------------------------------------------


class FakeRepo:
    """配置表 + 审计链（只实现任务页用到的方法）。"""

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], ConfigEntry] = {}
        self.audits: list[AuditRecord] = []

    def seed(self, key: str, value: Any) -> None:
        self.entries[(key, SCOPE_GLOBAL)] = ConfigEntry(
            key=key,
            scope=SCOPE_GLOBAL,
            value=value,
            value_type=infer_value_type(value),
            description=None,
            updated_by=ACTOR_NAME,
            updated_at=datetime(2026, 11, 20, 16, 0, tzinfo=CN_TZ),
        )

    async def list_entries(self, group: str | None) -> list[ConfigEntry]:
        rows = [
            entry
            for entry in self.entries.values()
            if group is None or entry.group == group
        ]
        return sorted(rows, key=lambda entry: (entry.key, entry.scope))

    async def list_groups(self) -> list[str]:
        return sorted({entry.group for entry in self.entries.values()})

    async def get_entry(self, key: str, scope: str) -> ConfigEntry | None:
        return self.entries.get((key, scope))

    async def upsert(self, entry: ConfigEntry, *, by: str, now: datetime) -> ConfigEntry:
        saved = replace(entry, updated_by=by, updated_at=now)
        self.entries[(entry.key, entry.scope)] = saved
        return saved

    async def list_history(self, key: str, scope: str, *, limit: int) -> list[Any]:
        return []

    async def get_version(self, version_id: int) -> Any:
        return None

    async def add_audit(self, record: AuditRecord) -> None:
        self.audits.append(record)

    async def commit(self) -> None:
        return None


class FakeScheduler:
    def __init__(
        self,
        *,
        jobs: dict[str, str] | None = None,
        intervals: dict[str, float] | None = None,
        health: dict[str, dict[str, Any]] | None = None,
        conflict: set[str] | None = None,
        running: list[str] | None = None,
        weekly: set[str] | None = None,
        week_done: set[str] | None = None,
        weekly_attempts: dict[str, list[str]] | None = None,
        weekly_history_ready: dict[str, bool] | None = None,
        trading_day_only: set[str] | None = None,
    ) -> None:
        self._jobs = jobs if jobs is not None else {"pools": "15:05", "seal:10:00": "10:00"}
        self._intervals = intervals if intervals is not None else {"agenda-dispatch": 30.0}
        self._health = health or {}
        self._conflict = conflict or set()
        self._running = running or []
        self._weekly = weekly or set()
        self._week_done = week_done or set()
        self._weekly_attempts = weekly_attempts or {}
        self._weekly_history_ready = weekly_history_ready or {}
        self._trading_day_only = trading_day_only or set()
        self.ran: list[str] = []
        self.resumed: list[str] = []
        self._off: set[str] = set()

    def enabled(self, name: str) -> bool:
        return name not in self._off

    def resume_interval(self, name: str) -> None:
        self.resumed.append(name)

    def status(self) -> dict[str, Any]:
        return {
            "jobs": [
                {
                    "name": name,
                    "at": at,
                    "weekly": name in self._weekly,
                    "week_done": name in self._week_done,
                    "trading_day_only": name not in self._trading_day_only,
                    "weekly_history_ready": (
                        self._weekly_history_ready.get(name, True)
                        if name in self._weekly
                        else None
                    ),
                    "weekly_attempts": (
                        list(self._weekly_attempts.get(name, []))
                        if name in self._weekly
                        else []
                    ),
                }
                for name, at in self._jobs.items()
            ],
            "interval_jobs": [
                {"name": name, "seconds": seconds}
                for name, seconds in self._intervals.items()
            ],
            "running": list(self._running),
            "server_time": "2026-11-20T15:05:00+08:00",
        }

    def health(self) -> dict[str, dict[str, Any]]:
        return dict(self._health)

    async def run_now(self, name: str) -> dict[str, Any]:
        if name in self._conflict:
            raise Conflict(f"{name} 正在运行中")
        self.ran.append(name)
        return {
            "name": name,
            "ok": True,
            "duration_ms": 1.5,
            "result": {"rows": 3},
            "error": None,
        }


class FakeMatcher:
    def __init__(self) -> None:
        self._enabled = True
        self._health: dict[str, Any] = {"state": "ok"}
        self.triggered = 0

    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled

    def status(self) -> dict[str, Any]:
        return {"name": "matcher", "enabled": self._enabled, "interval_seconds": 3.0}

    def health(self) -> dict[str, Any]:
        return dict(self._health)

    async def trigger(self) -> dict[str, Any]:
        self.triggered += 1
        return {"name": "matcher", "ok": True, "duration_ms": 2.0, "result": {}, "error": None}


class FakeHistory:
    """`TaskRunWriterPort` 的记录版。"""

    def __init__(self) -> None:
        self.started_calls: list[tuple[str, str]] = []
        self.finished_calls: list[dict[str, Any]] = []
        self._next_id = 1

    async def started(self, task_name: str, *, trigger: str, started_at: datetime):
        self.started_calls.append((task_name, trigger))
        run_id = self._next_id
        self._next_id += 1
        return run_id

    async def finished(self, run_id, **kwargs) -> None:
        self.finished_calls.append({"run_id": run_id, **kwargs})

    async def abandon_running(self, **kwargs: Any) -> int:
        return 0

    async def successful_results_since(self, *, since: datetime) -> dict[str, Any]:
        return {}

    async def successful_result_variants(self, *, since: datetime, task_names):
        return {name: [] for name in task_names}

    async def attempt_times_since(self, *, since: datetime, task_names):
        return {name: [] for name in task_names}


class FakeStore:
    def __init__(self, rows: list[TaskRunRecord]) -> None:
        self.rows = rows
        self.calls: list[dict[str, Any]] = []

    async def list_runs(self, *, task_name, page, page_size):
        from app.shared.kernel.pagination import page_meta

        self.calls.append({"task_name": task_name, "page": page, "page_size": page_size})
        rows = [row for row in self.rows if task_name in (None, row.task_name)]
        total = len(rows)
        meta = page_meta(max(1, page), page_size, total)
        start = (meta["page"] - 1) * page_size
        return rows[start : start + page_size], meta


class _Clock:
    def is_trading_day(self, day: date) -> bool:
        return True


class _CalendarAdapter:
    async def get_calendar(self) -> _Clock:
        return _Clock()


class _Market:
    calendar = _CalendarAdapter()


def _at(hour: int, minute: int) -> datetime:
    return datetime(2026, 11, 20, hour, minute, tzinfo=CN_TZ)


def _view(fact: dict[str, Any], name: str) -> dict[str, Any]:
    return next(item for item in fact["items"] if item["name"] == name)


# -- 任务视图 -------------------------------------------------------------


def test_list_tasks_covers_daily_interval_and_matcher() -> None:
    scheduler = FakeScheduler(
        health={
            "pools": {
                "state": "ok",
                "trigger": "schedule",
                "started_at": "2026-11-20T15:05:01+08:00",
                "finished_at": "2026-11-20T15:05:03+08:00",
                "duration_ms": 2000,
                "result": {"rows": 12},
                "error": None,
                "last_success_at": "2026-11-20T15:05:03+08:00",
            }
        }
    )
    matcher = FakeMatcher()
    fact = ListTasks(scheduler, matcher).execute(now=_at(15, 30))

    pools = _view(fact, "pools")
    assert pools["kind"] == KIND_DAILY
    assert pools["schedule"] == "15:05"
    assert pools["enabled"] is True
    assert pools["last"]["result"] == {"rows": 12}
    assert pools["next_run"] == "2026-11-21T15:05:00+08:00"

    agenda = _view(fact, "agenda-dispatch")
    assert agenda["kind"] == KIND_INTERVAL
    assert agenda["schedule"] == "every 30s"
    assert agenda["next_run"] is None  # 从未跑过：页面显示「待跑」，不编造时间

    matcher_view = _view(fact, "matcher")
    assert matcher_view["kind"] == KIND_MATCHER
    assert matcher_view["schedule"] == "every 3s"
    assert matcher_view["last"]["state"] == "ok"
    # daily 在前、interval 居中、matcher 收尾
    assert [item["kind"] for item in fact["items"]] == [
        KIND_DAILY,
        KIND_DAILY,
        KIND_INTERVAL,
        KIND_MATCHER,
    ]


def test_list_tasks_uses_weekly_attempts_for_next_run() -> None:
    """周更任务未成功时，`next_run` = 最后一次尝试 started_at + 当天退避，不是「明天 at」。

    展示值与调度器 gate 共用 `next_run_at` 的同一套计算（见
    `test_next_run_matches_scheduler_weekly_gate`）。
    """
    scheduler = FakeScheduler(
        jobs={"members": "16:00"},
        weekly={"members"},
        week_done=set(),
        weekly_attempts={"members": ["2026-11-20T16:00:00+08:00"]},
    )
    fact = ListTasks(scheduler, FakeMatcher()).execute(now=_at(16, 10))
    members = _view(fact, "members")
    # 16:00 尝试一次失败 → 30m 退避 → 16:30（晚于当天 16:00 的槽位）
    assert members["next_run"] == "2026-11-20T16:30:00+08:00"

    done = FakeScheduler(
        jobs={"members": "16:00"},
        weekly={"members"},
        week_done={"members"},
        weekly_attempts={"members": ["2026-11-20T16:00:00+08:00"]},
    )
    fact_done = ListTasks(done, FakeMatcher()).execute(now=_at(16, 10))
    # 本周已成功 → 下一个交易日（周一）16:00
    assert _view(fact_done, "members")["next_run"] == "2026-11-23T16:00:00+08:00"


def test_list_tasks_marks_paused_and_running() -> None:
    scheduler = FakeScheduler(running=["pools"])
    scheduler._off.add("pools")
    fact = ListTasks(scheduler, FakeMatcher()).execute(now=_at(15, 30))
    pools = _view(fact, "pools")
    assert pools["enabled"] is False
    assert pools["running"] is True


def test_next_run_daily_skips_non_trading_days() -> None:
    moment = _at(16, 0)

    def _closed(day: date) -> bool:
        return day.weekday() < 5  # 周末休市

    result = next_run_at(
        KIND_DAILY, now=moment, at=time(15, 5), is_trading_day=_closed
    )
    assert result is not None
    assert result.date() == date(2026, 11, 23)  # 周日的 15:05 已过 → 下周一
    assert result.hour == 15 and result.minute == 5


# -- 日更 next_run：非交易日口径（等价重构的守恒用例） -------------------------
# 下面新增的 5 个用例在重构前的实现上同样是绿的：它们钉住的是「行为没变」
# （非交易日仍一律跳到下一交易日、无日历仍显示原值），不是本片修复了 next_run 行为的
# 回归证据。真正的行为变化只有 `trading_day_only=False` 的 overseas 任务（见
# `test_next_run_overseas_ignores_ashare_trading_calendar`），不要混为一谈。


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        # 交易日 + 今天 at 未过 → 今天
        (datetime(2026, 12, 1, 10, 0, tzinfo=CN_TZ), datetime(2026, 12, 1, 15, 5, tzinfo=CN_TZ)),
        # 交易日 + 今天 at 已过 → 下一个交易日
        (datetime(2026, 12, 1, 16, 0, tzinfo=CN_TZ), datetime(2026, 12, 2, 15, 5, tzinfo=CN_TZ)),
        # 非交易日（周六）+ 今天 at 未过 → 下一个交易日，**不能显示今天**
        (datetime(2026, 12, 5, 10, 0, tzinfo=CN_TZ), datetime(2026, 12, 7, 15, 5, tzinfo=CN_TZ)),
        # 非交易日 + 今天 at 已过 → 下一个交易日
        (datetime(2026, 12, 5, 16, 0, tzinfo=CN_TZ), datetime(2026, 12, 7, 15, 5, tzinfo=CN_TZ)),
    ],
)
def test_next_run_daily_non_trading_day_always_next_trading_day(
    now: datetime, expected: datetime
) -> None:
    """非交易日对**所有** daily 任务都展示下一个交易日的 `at`（不只 weekly）。

    今天的 `at` 未过也要判断交易日：gate 在非交易日不会放行，今天这个时点不可执行。

    守恒用例：重构前后同一行为，不是行为修复的回归证据。
    """
    result = next_run_at(
        KIND_DAILY,
        now=now,
        at=time(15, 5),
        is_trading_day=lambda day: day.weekday() < 5,
    )
    assert result == expected


def test_next_run_daily_without_calendar_shows_raw_slot() -> None:
    """无日历时保守显示原值：不知道周六休市，就按每天都是交易日算，不编造下周一。

    守恒用例：重构前后同一行为，不是行为修复的回归证据。
    """
    before = next_run_at(
        KIND_DAILY, now=datetime(2026, 12, 5, 10, 0, tzinfo=CN_TZ), at=time(15, 5)
    )
    after = next_run_at(
        KIND_DAILY, now=datetime(2026, 12, 5, 16, 0, tzinfo=CN_TZ), at=time(15, 5)
    )
    assert before == datetime(2026, 12, 5, 15, 5, tzinfo=CN_TZ)
    assert after == datetime(2026, 12, 6, 15, 5, tzinfo=CN_TZ)


def test_next_run_overseas_ignores_ashare_trading_calendar() -> None:
    """`trading_day_only=False` 的任务（overseas）在 A 股休市日照常运行。

    周六 10:00 应显示当天 16:20（不是下周一）；当天 16:20 已过则显示下一自然日。
    这是本片真正修的行为：此前展示层无条件套「下一个 A 股交易日」规则。
    """

    def _closed(day: date) -> bool:
        return day.weekday() < 5  # 周末休市

    before = next_run_at(
        KIND_DAILY,
        now=datetime(2026, 12, 5, 10, 0, tzinfo=CN_TZ),
        at=time(16, 20),
        is_trading_day=_closed,
        trading_day_only=False,
    )
    after = next_run_at(
        KIND_DAILY,
        now=datetime(2026, 12, 5, 17, 0, tzinfo=CN_TZ),
        at=time(16, 20),
        is_trading_day=_closed,
        trading_day_only=False,
    )

    assert before == datetime(2026, 12, 5, 16, 20, tzinfo=CN_TZ)
    assert after == datetime(2026, 12, 6, 16, 20, tzinfo=CN_TZ)


def test_next_run_weekly_non_trading_manual_attempt_shows_next_trading_day() -> None:
    """非交易日的手动尝试不能让 next_run 落回周六（gate 当天不会放行）。

    守恒用例：重构前后同一行为，不是行为修复的回归证据。
    """
    saturday_attempt = datetime(2026, 12, 5, 16, 0, tzinfo=CN_TZ)
    result = next_run_at(
        KIND_DAILY,
        now=datetime(2026, 12, 5, 16, 10, tzinfo=CN_TZ),
        at=time(16, 0),
        is_trading_day=lambda day: day.weekday() < 5,
        weekly=True,
        week_done=False,
        weekly_attempts=[saturday_attempt],
    )
    assert result == datetime(2026, 12, 7, 16, 0, tzinfo=CN_TZ)


def test_next_run_weekly_compares_week_done() -> None:
    """周更任务本周已成功后，next_run 必须跳到下周，而不是显示明天。"""

    def _trading(day: date) -> bool:
        return day.weekday() < 5

    tuesday = datetime(2026, 11, 24, 16, 0, tzinfo=CN_TZ)
    done = next_run_at(
        KIND_DAILY,
        now=tuesday,
        at=time(16, 0),
        is_trading_day=_trading,
        weekly=True,
        week_done=True,
    )
    pending = next_run_at(
        KIND_DAILY,
        now=tuesday,
        at=time(16, 0),
        is_trading_day=_trading,
        weekly=True,
        week_done=False,
    )

    assert done is not None and done.date() == date(2026, 11, 30)  # 下周一
    assert pending is not None and pending.date() == date(2026, 11, 25)  # 明天继续补跑


def test_next_run_weekly_week_done_takes_precedence_over_natural_day_slot() -> None:
    """weekly + `trading_day_only=False` 时，完成标记必须优先于「当天/下一自然日」。

    旧实现先判 `not trading_day_only` 并直接返回，`week_done=True` 被绕过：本周已成功
    的任务仍显示明天 16:00，而 gate 当天会直接跳过它。完成标记优先，展示下周。
    """
    tuesday = datetime(2026, 11, 24, 16, 0, tzinfo=CN_TZ)
    result = next_run_at(
        KIND_DAILY,
        now=tuesday,
        at=time(16, 0),
        is_trading_day=lambda day: day.weekday() < 5,
        weekly=True,
        week_done=True,
        trading_day_only=False,
    )
    # 不跟 A 股日历，按自然周周一；不能被周末休市再推到周二。
    assert result == datetime(2026, 11, 30, 16, 0, tzinfo=CN_TZ)


def test_next_run_weekly_after_failure_shows_retry_not_tomorrow() -> None:
    """周更失败后实际 30 分钟后重试：next_run 必须是今天 16:30，不能显示明天 16:00。"""

    def _trading(day: date) -> bool:
        return day.weekday() < 5

    tuesday = datetime(2026, 11, 24, 16, 10, tzinfo=CN_TZ)
    first = datetime(2026, 11, 24, 16, 0, tzinfo=CN_TZ)
    retry = next_run_at(
        KIND_DAILY,
        now=tuesday,
        at=time(16, 0),
        is_trading_day=_trading,
        weekly=True,
        week_done=False,
        weekly_attempts=[first],
    )
    # 第 3 次尝试（16:00 / 16:40 / 17:40）之后 → 2h 退避 → 19:40
    backoff = next_run_at(
        KIND_DAILY,
        now=datetime(2026, 11, 24, 18, 0, tzinfo=CN_TZ),
        at=time(16, 0),
        is_trading_day=_trading,
        weekly=True,
        week_done=False,
        weekly_attempts=[
            first,
            datetime(2026, 11, 24, 16, 40, tzinfo=CN_TZ),
            datetime(2026, 11, 24, 17, 40, tzinfo=CN_TZ),
        ],
    )

    assert retry == datetime(2026, 11, 24, 16, 30, tzinfo=CN_TZ)
    assert backoff == datetime(2026, 11, 24, 19, 40, tzinfo=CN_TZ)


def test_next_run_weekly_exhausted_shows_next_trading_day() -> None:
    """今天 4 次尝试用完（gate 当天不再放行）→ 展示下一个交易日的 at，而不是 +4h。"""

    def _trading(day: date) -> bool:
        return day.weekday() < 5

    attempts = [
        datetime(2026, 11, 24, hour, minute, tzinfo=CN_TZ)
        for hour, minute in ((16, 0), (16, 40), (17, 40), (19, 40))
    ]
    tuesday = next_run_at(
        KIND_DAILY,
        now=datetime(2026, 11, 24, 20, 0, tzinfo=CN_TZ),
        at=time(16, 0),
        is_trading_day=_trading,
        weekly=True,
        week_done=False,
        weekly_attempts=attempts,
    )
    # 周五 4 次用完 → 跳过周末 → 下周一 16:00
    friday_attempts = [
        datetime(2026, 11, 20, hour, minute, tzinfo=CN_TZ)
        for hour, minute in ((16, 0), (16, 40), (17, 40), (19, 40))
    ]
    friday = next_run_at(
        KIND_DAILY,
        now=datetime(2026, 11, 20, 20, 0, tzinfo=CN_TZ),
        at=time(16, 0),
        is_trading_day=_trading,
        weekly=True,
        week_done=False,
        weekly_attempts=friday_attempts,
    )

    assert tuesday == datetime(2026, 11, 25, 16, 0, tzinfo=CN_TZ)
    assert friday == datetime(2026, 11, 23, 16, 0, tzinfo=CN_TZ)


class _WeekendClosedClock:
    def is_trading_day(self, day: date) -> bool:
        return day.weekday() < 5


class _WeekendClosedCalendar:
    async def get_calendar(self) -> _WeekendClosedClock:
        return _WeekendClosedClock()


def test_list_tasks_next_run_skips_weekend_when_calendar_present() -> None:
    """日历可用时 daily 任务的 next_run 跳过周末（item 149 缺口）。

    周五 15:30 看 15:05 的任务：当天已过，下一个执行日是周一，不是周六。
    """
    scheduler = FakeScheduler(jobs={"pools": "15:05"})
    calendar = asyncio.run(_WeekendClosedCalendar().get_calendar())

    fact = ListTasks(
        scheduler, FakeMatcher(), is_trading_day=calendar.is_trading_day
    ).execute(now=_at(15, 30))

    assert _view(fact, "pools")["next_run"] == "2026-11-23T15:05:00+08:00"


def test_list_tasks_non_trading_day_uses_next_trading_at_even_before_at() -> None:
    """周六 10:00 看 15:05 的任务：今天的 at 还没到，但 gate 不会放行 → 下周一。

    守恒用例：重构前后同一行为，不是行为修复的回归证据。
    """
    scheduler = FakeScheduler(jobs={"pools": "15:05"})
    calendar = asyncio.run(_WeekendClosedCalendar().get_calendar())

    fact = ListTasks(
        scheduler, FakeMatcher(), is_trading_day=calendar.is_trading_day
    ).execute(now=datetime(2026, 12, 5, 10, 0, tzinfo=CN_TZ))

    assert _view(fact, "pools")["next_run"] == "2026-12-07T15:05:00+08:00"


def test_list_tasks_without_calendar_keeps_raw_slot_on_weekend() -> None:
    """日历缺失时 ListTasks 保守显示原值时点，不猜交易日。

    守恒用例：重构前后同一行为，不是行为修复的回归证据。
    """
    scheduler = FakeScheduler(jobs={"pools": "15:05"})
    fact = ListTasks(scheduler, FakeMatcher()).execute(
        now=datetime(2026, 12, 5, 10, 0, tzinfo=CN_TZ)
    )
    assert _view(fact, "pools")["next_run"] == "2026-12-05T15:05:00+08:00"


def test_list_tasks_overseas_keeps_today_slot_on_weekend() -> None:
    """周末的后台任务页：overseas 显示当天 16:20，普通 A 股任务仍显示下周一。"""
    scheduler = FakeScheduler(
        jobs={"pools": "15:05", "overseas": "16:20"},
        trading_day_only={"overseas"},
    )
    calendar = asyncio.run(_WeekendClosedCalendar().get_calendar())

    fact = ListTasks(
        scheduler, FakeMatcher(), is_trading_day=calendar.is_trading_day
    ).execute(now=datetime(2026, 12, 5, 10, 0, tzinfo=CN_TZ))

    overseas = _view(fact, "overseas")
    assert overseas["next_run"] == "2026-12-05T16:20:00+08:00"
    assert overseas["trading_day_only"] is False
    pools = _view(fact, "pools")
    assert pools["next_run"] == "2026-12-07T15:05:00+08:00"
    assert pools["trading_day_only"] is True


def test_next_run_interval_uses_last_started_plus_interval() -> None:
    result = next_run_at(
        KIND_INTERVAL,
        now=_at(10, 0),
        interval_seconds=30,
        last_started_at=_at(9, 59),
    )
    assert result == _at(9, 59) + timedelta(seconds=30)


def test_config_key_slugifies_task_names() -> None:
    assert config_slug("seal:10:00") == "seal_10_00"
    assert config_key("sector-flow") == "task.sector_flow.enabled"
    assert config_key("matcher") == "task.matcher.enabled"


# -- 立即执行 -------------------------------------------------------------


def test_run_task_delegates_to_scheduler_and_audits() -> None:
    repo = FakeRepo()
    scheduler = FakeScheduler()
    result = asyncio.run(
        RunTask(repo, scheduler, FakeMatcher()).execute(
            "pools", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
        )
    )
    assert scheduler.ran == ["pools"]
    assert result["kind"] == KIND_DAILY
    assert result["ok"] is True
    assert repo.audits[-1].action == AUDIT_RUN_ACTION
    assert repo.audits[-1].subject_id == "pools"
    assert repo.audits[-1].detail["trigger"] == "manual"


def test_run_task_routes_matcher_to_run_once() -> None:
    matcher = FakeMatcher()
    result = asyncio.run(
        RunTask(FakeRepo(), FakeScheduler(), matcher).execute(
            "matcher", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
        )
    )
    assert matcher.triggered == 1
    assert result["kind"] == KIND_MATCHER


def test_run_unknown_task_is_404_and_does_not_audit() -> None:
    repo = FakeRepo()
    with pytest.raises(NotFound):
        asyncio.run(
            RunTask(repo, FakeScheduler(), FakeMatcher()).execute(
                "nope", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
            )
        )
    assert repo.audits == []


def test_run_conflict_is_409_and_does_not_audit() -> None:
    repo = FakeRepo()
    scheduler = FakeScheduler(conflict={"pools"})
    with pytest.raises(Conflict):
        asyncio.run(
            RunTask(repo, scheduler, FakeMatcher()).execute(
                "pools", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
            )
        )
    assert repo.audits == []


# -- 暂停 / 恢复 ----------------------------------------------------------


def test_pause_writes_task_config_switch_and_audit() -> None:
    repo = FakeRepo()
    switch = TaskSwitch()
    matcher = FakeMatcher()
    scheduler = FakeScheduler()
    asyncio.run(
        PauseTask(repo, scheduler, matcher, switch).execute(
            "pools", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
        )
    )

    entry = repo.entries[("task.pools.enabled", SCOPE_GLOBAL)]
    assert entry.value is False
    assert switch.enabled("pools") is False
    assert switch.enabled("seal:10:00") is True  # 只停被点的那个
    assert repo.audits[-1].action == AUDIT_PAUSE_ACTION
    assert repo.audits[-1].detail["config_key"] == "task.pools.enabled"

    asyncio.run(
        ResumeTask(repo, scheduler, matcher, switch).execute(
            "pools", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
        )
    )
    assert repo.entries[("task.pools.enabled", SCOPE_GLOBAL)].value is True
    assert switch.enabled("pools") is True
    assert repo.audits[-1].action == AUDIT_RESUME_ACTION


def test_pause_matcher_takes_effect_immediately() -> None:
    switch = TaskSwitch()
    matcher = FakeMatcher()
    asyncio.run(
        PauseTask(FakeRepo(), FakeScheduler(), matcher, switch).execute(
            "matcher", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
        )
    )
    assert matcher.enabled() is False
    asyncio.run(
        ResumeTask(FakeRepo(), FakeScheduler(), matcher, switch).execute(
            "matcher", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
        )
    )
    assert matcher.enabled() is True


def test_switch_from_entries_and_scheduler_enabled_honours_it() -> None:
    repo = FakeRepo()
    repo.seed("task.pools.enabled", False)
    repo.seed("task.matcher.enabled", False)
    repo.seed("task.not_a_bool.enabled", "false")  # 脏数据：忽略，按默认开
    switch = TaskSwitch.from_entries(list(repo.entries.values()))
    assert switch.enabled("pools") is False
    assert switch.enabled("matcher") is False
    assert switch.enabled("not_a_bool") is True

    calls: list[str] = []

    async def _run() -> dict:
        calls.append("done")
        return {}

    scheduler = DataScheduler(
        settings, _Market(), is_enabled=switch.enabled  # type: ignore[arg-type]
    )
    scheduler._jobs = [Job("pools", time(15, 5), _run)]
    assert asyncio.run(scheduler.tick(now=_at(15, 6))) == []
    assert calls == []

    switch.set("pools", True)
    assert asyncio.run(scheduler.tick(now=_at(15, 7))) == ["pools"]
    assert calls == ["done"]


def test_resume_interval_task_restarts_cooldown() -> None:
    switch = TaskSwitch()
    scheduler = FakeScheduler()

    async def _noop() -> dict:
        return {}

    real = DataScheduler(settings, _Market(), is_enabled=switch.enabled)  # type: ignore[arg-type]
    real.add_interval_job("agenda-dispatch", 30.0, _noop)
    asyncio.run(
        ResumeTask(FakeRepo(), scheduler, FakeMatcher(), switch).execute(
            "agenda-dispatch", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
        )
    )
    assert scheduler.resumed == ["agenda-dispatch"]

    # 暂停很久后 `_last_run` 停在旧值：不重算就绪时间的话下一 tick 会立刻补跑
    real._last_run["agenda-dispatch"] = 0.0

    async def _tick_after_resume() -> list[str]:
        real.resume_interval("agenda-dispatch")
        return await real._tick_intervals()

    assert asyncio.run(_tick_after_resume()) == []

    # 非节律任务恢复时不需要冷却（由 resume_interval 自己判空）
    real.resume_interval("pools")


# -- 执行历史 -------------------------------------------------------------


class _CM:
    def __init__(self, session: Any) -> None:
        self._session = session

    async def __aenter__(self) -> Any:
        return self._session

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeSession:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.executed: list[Any] = []
        self.commits = 0

    def add(self, row: Any) -> None:
        row.id = 7
        self.added.append(row)

    async def execute(self, stmt: Any) -> None:
        self.executed.append(stmt)

    async def commit(self) -> None:
        self.commits += 1


def test_recorder_inserts_running_then_updates_same_row() -> None:
    session = _FakeSession()
    recorder = SqlTaskRunRecorder(scope=lambda: _CM(session))  # type: ignore[arg-type]

    run_id = asyncio.run(
        recorder.started("pools", trigger="schedule", started_at=_at(15, 5))
    )
    assert run_id == 7
    assert session.added[0].status == "running"
    assert session.added[0].trigger == "schedule"

    asyncio.run(
        recorder.finished(
            run_id,
            ok=True,
            finished_at=_at(15, 5),
            duration_ms=12.6,
            result={"rows": 1},
        )
    )
    assert session.commits == 2
    assert len(session.executed) == 1
    assert "task_run" in str(session.executed[0])


def test_recorder_swallows_write_failures() -> None:
    class _Broken:
        async def __aenter__(self):
            raise RuntimeError("db down")

        async def __aexit__(self, *exc: object) -> bool:
            return False

    recorder = SqlTaskRunRecorder(scope=lambda: _Broken())  # type: ignore[arg-type]
    assert asyncio.run(recorder.started("pools", trigger="manual", started_at=_at(9, 0))) is None
    # 无 run_id 时直接返回，不碰库
    asyncio.run(recorder.finished(None, ok=False, finished_at=_at(9, 0), duration_ms=1))
    # 有 run_id 但库挂了：只记日志，不抛
    asyncio.run(recorder.finished(1, ok=True, finished_at=_at(9, 0), duration_ms=1))


def test_scheduler_writes_history_for_manual_and_scheduled_runs() -> None:
    history = FakeHistory()

    async def _ok() -> dict:
        return {"done": 1}

    async def _boom() -> dict:
        raise RuntimeError("upstream timeout")

    scheduler = DataScheduler(settings, _Market(), history=history)  # type: ignore[arg-type]
    scheduler._jobs = [Job("pools", time(15, 5), _ok), Job("flows", time(15, 20), _boom)]

    asyncio.run(scheduler.run_now("pools"))
    assert history.started_calls == [("pools", "manual")]
    assert history.finished_calls[-1]["run_id"] == 1
    assert history.finished_calls[-1]["ok"] is True
    assert history.finished_calls[-1]["result"] == {"done": 1}

    asyncio.run(scheduler.run_now("flows"))
    assert history.finished_calls[-1]["ok"] is False
    assert "upstream timeout" in history.finished_calls[-1]["error"]


class _EmptyRepo:
    """收盘后的 run_once 只做 T+1 解锁兜底（item 88 P1-1）：无账户即无操作。"""

    async def list_accounts(self):
        return []

    async def commit(self) -> None:
        pass


@asynccontextmanager
async def _empty_repo_scope():
    yield _EmptyRepo()


def test_matcher_run_once_writes_history_and_conflicts_when_running() -> None:
    history = FakeHistory()
    matcher = OrderMatcher(
        repo_scope=_empty_repo_scope,  # T+1 解锁会碰仓储，其余撮合路径不跑
        market=None,  # type: ignore[arg-type]
        settings=settings,
        history=history,
    )
    summary = asyncio.run(matcher.run_once(now=_at(20, 0)))
    assert summary.scanned == 0
    assert history.started_calls == [("matcher", "schedule")]
    assert history.finished_calls[-1]["ok"] is True

    matcher.set_enabled(False)
    assert matcher.enabled() is False
    matcher._running = True
    with pytest.raises(Conflict):
        asyncio.run(matcher.trigger())


def test_history_filters_by_name_and_paginates() -> None:
    rows = [
        TaskRunRecord(
            task_name="pools",
            status="ok",
            trigger="schedule",
            started_at=_at(15, 5),
            id=3,
        ),
        TaskRunRecord(
            task_name="pools",
            status="error",
            trigger="manual",
            started_at=_at(14, 5),
            id=2,
            error="boom",
        ),
        TaskRunRecord(
            task_name="matcher",
            status="ok",
            trigger="schedule",
            started_at=_at(13, 5),
            id=1,
        ),
    ]
    store = FakeStore(rows)

    fact = asyncio.run(ListTaskHistory(store).execute(name="  pools  ", page=1, page_size=1))
    assert store.calls[-1]["task_name"] == "pools"  # 空白被 trim
    assert fact["name"] == "pools"
    assert len(fact["items"]) == 1
    assert fact["pagination"] == {
        "page": 1,
        "page_size": 1,
        "total": 2,
        "total_pages": 2,
    }

    all_rows = asyncio.run(ListTaskHistory(store).execute(name="", page=1, page_size=50))
    assert all_rows["name"] is None
    assert all_rows["pagination"]["total"] == 3
    assert [item["id"] for item in all_rows["items"]] == [3, 2, 1]


def test_list_tasks_weekly_not_ready_has_null_next_run() -> None:
    """周更状态未恢复时，`next_run` 必须是 null（页面显示「待跑」），不能编造时点。"""
    scheduler = FakeScheduler(
        jobs={"members": "16:00"},
        weekly={"members"},
        weekly_history_ready={"members": False},
    )
    fact = ListTasks(scheduler, FakeMatcher()).execute(now=_at(16, 10))
    members = _view(fact, "members")

    assert members["weekly_history_ready"] is False
    assert members["next_run"] is None

    ready = FakeScheduler(
        jobs={"members": "16:00"},
        weekly={"members"},
        weekly_history_ready={"members": True},
    )
    ready_fact = ListTasks(ready, FakeMatcher()).execute(now=_at(16, 10))
    assert _view(ready_fact, "members")["next_run"] is not None


# -- 七轮 P3：「正在运行中」409 进 data.code 信封（HTTP 级） --------------------


def test_admin_run_task_running_conflict_exposes_code_in_409_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 级钉住 `system.task_running` 出现在 409 信封 `data.code`。

    前两条只钉异常 `to_payload()`；本条走真路由 `POST /api/v1/admin/tasks/{name}/run`
    → `RunTask` → 真 `DataScheduler.run_now`（拒绝来自同一条 raise）→ DomainError
    处理器（与 `main.py` 同款 `api_error` 信封）。断言对象是响应体——信封若丢
    code，前端按码分流的口径就落空。运行位用注入构造（本条只证明信封形态；
    「运行中被拒」的真并发红绿在 test_scheduler 的 `test_run_now_running_conflict_carries_stable_code`）。
    """
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient

    from app.identity.api import admin_deps
    from app.identity.domain.admin import (
        AdminPrincipal,
        AdminRole,
        AdminStatus,
        AdminUser,
    )
    from app.shared.infra.db import get_session
    from app.shared.kernel.envelope import api_error
    from app.shared.kernel.errors import DomainError
    from app.system.api import admin_tasks_routes
    from app.system.domain.task import RUN_PERMISSION
    from tests.test_scheduler import _Market

    async def _noop() -> dict:
        return {}

    principal = AdminPrincipal(
        user=AdminUser(
            id=ACTOR_ID,
            username="alice",
            display_name=None,
            role="alice",
            status=AdminStatus.ACTIVE,
            failed_attempts=0,
            locked_until=None,
            must_change_password=False,
            last_login_at=None,
            password_hash="x",
        ),
        role=AdminRole("alice", None, (RUN_PERMISSION,)),
        session_id="s-1",
        permissions=(RUN_PERMISSION,),
    )

    class _Auth:
        def __init__(self, repo) -> None:
            pass

        async def execute(self, token, *, policy=None, slide=None):
            return principal

    monkeypatch.setattr(admin_deps, "SqlAdminRepository", lambda session: object())
    monkeypatch.setattr(admin_deps, "AuthenticateAdminSession", _Auth)

    scheduler = DataScheduler(settings, _Market())  # type: ignore[arg-type]
    scheduler._jobs = [Job("members", time(16, 0), _noop)]
    scheduler._running.add("members")

    app = FastAPI()
    app.include_router(admin_tasks_routes.router)
    app.state.scheduler = scheduler
    app.state.trading = SimpleNamespace(matcher=object())

    @app.exception_handler(DomainError)
    async def _domain_error(request, exc: DomainError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content=api_error(exc))

    app.dependency_overrides[get_session] = lambda: object()

    response = TestClient(app).post(
        "/api/v1/admin/tasks/members/run",
        headers={
            "cookie": f"{settings.admin_cookie_name}=tok",
            "X-Admin-Request": "1",
        },
    )

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == 409
    assert body["data"]["code"] == "system.task_running"
    assert body["data"]["detail"]["name"] == "members"
    assert "正在运行中" in body["data"]["message"]
    # 被拒的手动触发不能把「第一条」的运行位清掉（run_now 在 add 之前抛）。
    assert scheduler._running == {"members"}


# -- 八轮 P3-2：matcher 在跑手动执行 409 进 data.code 信封（HTTP 级） ----------

LOOP_SCOPE = "session"  # 与 tests/conftest.py 的会话级环路口径一致


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_admin_run_matcher_running_conflict_exposes_code_in_409_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 级钉住撮合在跑时手动执行 → 409 信封 `data.code == "system.matcher_running"`。

    与七轮那条的实质差别在拒绝态的来历：这里**不注入** `_running`——真
    `OrderMatcher.run_once` 先跑起来，挂在 `_roll_t1` 进仓储这一真 await 点上
    （运行位由 run_once 自己置真、`finally` 自己清），随后并发走真路由
    `POST /api/v1/admin/tasks/matcher/run` → `RunTask` → `trigger()` → 同一条
    `matching.py` 的 raise。信封与稳定码只在真路由上才算数（前端按 `data.code`
    分流）；撮合逻辑本身不跑，也不碰 trading 域其它文件。
    鉴权沿用七轮口径：只替换凭据查询层，`require_admin`/`require_csrf`/权限判定走真。
    """
    import contextlib
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse

    from app.identity.api import admin_deps
    from app.identity.domain.admin import (
        AdminPrincipal,
        AdminRole,
        AdminStatus,
        AdminUser,
    )
    from app.shared.infra.db import get_session
    from app.shared.kernel.envelope import api_error
    from app.shared.kernel.errors import DomainError
    from app.shared.kernel.task_run import MATCHER_TASK_NAME, TRIGGER_SCHEDULE
    from app.system.api import admin_tasks_routes
    from app.system.domain.task import RUN_PERMISSION
    from tests.test_scheduler import _Market

    principal = AdminPrincipal(
        user=AdminUser(
            id=ACTOR_ID,
            username="alice",
            display_name=None,
            role="alice",
            status=AdminStatus.ACTIVE,
            failed_attempts=0,
            locked_until=None,
            must_change_password=False,
            last_login_at=None,
            password_hash="x",
        ),
        role=AdminRole("alice", None, (RUN_PERMISSION,)),
        session_id="s-1",
        permissions=(RUN_PERMISSION,),
    )

    class _Auth:
        def __init__(self, repo) -> None:
            pass

        async def execute(self, token, *, policy=None, slide=None):
            return principal

    monkeypatch.setattr(admin_deps, "SqlAdminRepository", lambda session: object())
    monkeypatch.setattr(admin_deps, "AuthenticateAdminSession", _Auth)

    # 把第一路挂在 `_roll_t1` 进仓储这一真 await 点上（慢上游的真实形态）。
    # 挂点必须在 run_once 的 try/finally 之内：`history.started()` 早于 try，
    # 挂在那里被 cancel 会漏掉 finally 的清位。
    entered = asyncio.Event()

    @asynccontextmanager
    async def _hanging_repo_scope():
        entered.set()
        await asyncio.Event().wait()  # 永不返回，由测试收尾 cancel；yield 到不了
        yield _EmptyRepo()

    history = FakeHistory()
    matcher = OrderMatcher(
        repo_scope=_hanging_repo_scope,  # 类型替身即可：断在仓储进入点，不碰行情
        market=None,  # type: ignore[arg-type]
        settings=settings,
        history=history,
    )
    app = FastAPI()
    app.include_router(admin_tasks_routes.router)
    app.state.scheduler = DataScheduler(settings, _Market())  # type: ignore[arg-type]
    app.state.trading = SimpleNamespace(matcher=matcher)

    @app.exception_handler(DomainError)
    async def _domain_error(request, exc: DomainError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content=api_error(exc))

    app.dependency_overrides[get_session] = lambda: object()

    async def _post_while_first_round_runs():
        in_flight = asyncio.create_task(matcher.run_once(trigger=TRIGGER_SCHEDULE))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert matcher._running is True  # 真在跑：运行位由 run_once 自己置真
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                return await client.post(
                    f"/api/v1/admin/tasks/{MATCHER_TASK_NAME}/run",
                    headers={
                        "cookie": f"{settings.admin_cookie_name}=tok",
                        "X-Admin-Request": "1",
                    },
                )
        finally:
            in_flight.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await in_flight

    response = await _post_while_first_round_runs()

    # 第一路收尾：cancel 走 finally，运行位被 run_once 自己清干净（不是被拒绝的第二路清的）。
    assert matcher._running is False

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == 409
    assert body["data"]["code"] == "system.matcher_running"
    assert body["data"]["detail"]["name"] == MATCHER_TASK_NAME
    assert "正在运行中" in body["data"]["message"]
    # 被拒的第二路不得在 task_run 上留下第二行 started（manual 触发在置运行位前就抛）。
    assert history.started_calls == [(MATCHER_TASK_NAME, TRIGGER_SCHEDULE)]
