"""行情采集调度器的时点/去重/交易日逻辑（纯内存，不连库不联网）。"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time

from app.core.config import settings
from app.shared.kernel.time import CN_TZ
from app.system.application.scheduler import DataScheduler, Job, _needs_another_round


class _Calendar:
    def __init__(self, trading: bool) -> None:
        self.trading = trading

    def is_trading_day(self, day: date) -> bool:
        return self.trading


class _CalendarAdapter:
    def __init__(self, trading: bool) -> None:
        self._calendar = _Calendar(trading)

    async def get_calendar(self) -> _Calendar:
        return self._calendar


class _Market:
    def __init__(self, trading: bool = True) -> None:
        self.calendar = _CalendarAdapter(trading)


def _at(hour: int, minute: int) -> datetime:
    return datetime(2026, 11, 20, hour, minute, tzinfo=CN_TZ)


def _scheduler(trading: bool = True) -> DataScheduler:
    scheduler = DataScheduler(settings, _Market(trading))  # type: ignore[arg-type]
    scheduler._jobs = []  # 用测试自己的任务表
    return scheduler


def test_job_runs_only_after_its_time_and_only_once_per_day():
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("done")
        return {"ok": True}

    scheduler = _scheduler()
    scheduler._jobs = [Job("pools", time(15, 5), _run)]

    async def scenario() -> None:
        assert await scheduler.tick(now=_at(15, 4)) == []
        assert await scheduler.tick(now=_at(15, 5)) == ["pools"]
        await asyncio.sleep(0)
        assert await scheduler.tick(now=_at(15, 6)) == []
        await asyncio.sleep(0)

    asyncio.run(scenario())
    assert calls == ["done"]


def test_non_trading_day_skips_everything():
    async def _run() -> dict:
        raise AssertionError("非交易日不应执行")

    scheduler = _scheduler(trading=False)
    scheduler._jobs = [Job("pools", time(0, 0), _run)]
    assert asyncio.run(scheduler.tick(now=_at(15, 30))) == []


def test_running_job_is_not_started_twice():
    started: list[int] = []

    async def _slow() -> dict:
        started.append(1)
        await asyncio.sleep(10)
        return {}

    scheduler = _scheduler()
    scheduler._jobs = [Job("slow", time(0, 0), _slow)]

    async def scenario() -> None:
        assert await scheduler.tick(now=_at(9, 30)) == ["slow"]
        assert await scheduler.tick(now=_at(9, 31)) == []
        assert scheduler._running == {"slow"}

    asyncio.run(scenario())
    assert started == [1]


def test_needs_another_round_ignores_non_string_skipped():
    """有些任务的 `skipped` 是明细 dict（不是原因字符串），不能拿去做集合判断。"""
    assert not _needs_another_round({"skipped": {"codes": ["000001"]}})
    assert _needs_another_round({"skipped": "empty"})


def test_force_session_does_not_move_job_times():
    """`scheduler_force_session` 只放开后台手动触发，不能改自动调度的时点。

    2026-11-23 事故：这个开关会把所有 Job 挪到 00:00，dev 一重启就全量采集。
    """
    forced = settings.model_copy(update={"scheduler_force_session": True})
    scheduler = DataScheduler(forced, _Market())  # type: ignore[arg-type]
    assert scheduler._jobs
    assert {job.at for job in scheduler._jobs} != {time(0, 0)}
    assert scheduler._jobs[0].at == time(10, 0)


def test_add_daily_job_runs_once_per_trading_day():
    """mandate 基准权益那类任务：每交易日 `at` 之后跑一次，重启也会补跑。"""
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("baseline")
        return {}

    scheduler = _scheduler()
    scheduler.add_daily_job("mandate-baseline", time(9, 20), _run)

    async def scenario() -> None:
        assert await scheduler.tick(now=_at(9, 19)) == []
        assert await scheduler.tick(now=_at(9, 20)) == ["mandate-baseline"]
        await asyncio.sleep(0)
        assert await scheduler.tick(now=_at(9, 21)) == []
        await asyncio.sleep(0)

    asyncio.run(scenario())
    assert calls == ["baseline"]


class _History:
    """最小 task_run 端口：返回固定的「今天已成功」结果。"""

    def __init__(self, results: dict[str, object] | None) -> None:
        self.results = results
        self.abandoned = 0
        self.since_calls: list[object] = []

    async def abandon_running(self, **kwargs: object) -> int:
        self.abandoned += 1
        return 0

    async def successful_results_since(self, *, since):
        self.since_calls.append(since)
        return self.results


def _history_scheduler(results: dict[str, object] | None) -> DataScheduler:
    scheduler = DataScheduler(
        settings, _Market(), history=_History(results)  # type: ignore[arg-type]
    )
    scheduler._jobs = []
    return scheduler


def test_restart_skips_tasks_already_successful_today():
    """重启后 `_done` 从 task_run 恢复：已成功的不再跑，没成功记录/没跑完的才补。"""
    history = _History(
        {
            "pools": {"pools": {"fact": {"rows": 10}, "gap": None}},
            "seal:10:00": {"seal": {"fact": {"written": 146}, "gap": None}},
            # 预算用尽还有 pending：ok 但没跑完，启动必须继续补
            "kline-daily": {"inserted": 3, "pending": 100, "stopped": "budget"},
            # 瞬时空结果：ok 但没跑完
            "auction-snapshot": {"skipped": "empty", "written": 0},
        }
    )
    calls: list[str] = []

    def _run(name: str):
        async def _inner() -> dict:
            calls.append(name)
            return {}

        return _inner

    scheduler = DataScheduler(
        settings, _Market(), history=history  # type: ignore[arg-type]
    )
    scheduler._jobs = [
        Job("pools", time(15, 5), _run("pools")),
        Job("seal:10:00", time(10, 0), _run("seal:10:00")),
        Job("kline-daily", time(15, 10), _run("kline-daily")),
        Job("auction-snapshot", time(9, 25), _run("auction-snapshot")),
        Job("never-ran", time(9, 20), _run("never-ran")),
    ]

    async def scenario() -> list[str]:
        started = await scheduler.tick(now=_at(15, 30))
        await asyncio.sleep(0.05)
        return started

    started = asyncio.run(scenario())
    assert started == ["kline-daily", "auction-snapshot", "never-ran"]
    assert "pools" not in calls and "seal:10:00" not in calls
    assert history.since_calls, "启动必须从 task_run 读当天成功记录"


def test_history_unreadable_does_not_fall_back_to_full_collection():
    """task_run 读失败时不能把「读不到」当成「今天没跑过」——那会重启全量采集。"""
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("pools")
        return {}

    scheduler = _history_scheduler(None)
    scheduler._jobs = [Job("pools", time(15, 5), _run)]

    async def scenario() -> list[str]:
        first = await scheduler.tick(now=_at(15, 30))
        second = await scheduler.tick(now=_at(15, 31))
        return first + second

    assert asyncio.run(scenario()) == []
    assert calls == []
