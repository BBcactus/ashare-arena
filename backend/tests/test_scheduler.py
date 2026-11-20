"""行情采集调度器的时点/去重/交易日逻辑（纯内存，不连库不联网）。"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time

from app.core.config import settings
from app.shared.kernel.time import CN_TZ
from app.system.application.scheduler import DataScheduler, Job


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


def test_force_session_moves_every_job_to_midnight():
    forced = settings.model_copy(update={"scheduler_force_session": True})
    scheduler = DataScheduler(forced, _Market())  # type: ignore[arg-type]
    assert scheduler._jobs
    assert {job.at for job in scheduler._jobs} == {time(0, 0)}
    assert len({job.name for job in scheduler._jobs}) == len(scheduler._jobs)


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


def test_add_daily_job_force_session_moves_to_midnight():
    """`scheduler_force_session=True` 时把时点挪到 00:00，本地/测试可直接触发。"""
    scheduler = _scheduler()
    original = settings.scheduler_force_session

    async def _run() -> dict:
        return {}

    try:
        settings.scheduler_force_session = True
        scheduler.add_daily_job("mandate-baseline", time(9, 20), _run)
    finally:
        settings.scheduler_force_session = original
    assert scheduler._jobs[-1].at == time(0, 0)
