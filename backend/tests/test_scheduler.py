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


async def _noop() -> dict:
    return {}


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


def test_non_trading_day_still_runs_overseas():
    """外盘跟的是美/亚/欧的日历：A 股休市（周末/假期）它照常收盘，必须照跑。

    2026-11-27 美股半日市收盘在北京 11-28 02:00，周末不跑就要等到 11-30 16:20 才入库——
    整个周末「外盘」卡片停在 11-25，owner 当成采集挂了报上来。
    """
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {}

    scheduler = _scheduler(trading=False)
    scheduler._jobs = [
        Job("pools", time(15, 5), _run),
        Job("overseas", time(16, 20), _run, trading_day_only=False),
    ]

    async def scenario() -> None:
        assert await scheduler.tick(now=_at(16, 19)) == []
        assert await scheduler.tick(now=_at(16, 20)) == ["overseas"]
        await asyncio.sleep(0)
        assert await scheduler.tick(now=_at(16, 21)) == []
        await asyncio.sleep(0)

    asyncio.run(scenario())
    assert calls == ["ran"]


def test_job_is_trading_day_only_by_default():
    """默认仍按 A 股交易日跑：只有显式置 `False` 的任务才享受非交易日放行。"""
    assert Job("pools", time(15, 5), _noop).trading_day_only is True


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


def test_terminal_failure_is_recorded_as_error_without_retry():
    """任务自己声明确定性失败（如竞价窗口已关）：task_run 标 error，且不重试。"""
    calls: list[int] = []

    async def job() -> dict:
        calls.append(1)
        return {
            "skipped": "window_missed",
            "failure": "竞价窗口已结束，未采到竞价数据",
        }

    scheduler = _scheduler()
    scheduler._jobs = [Job("auction-snapshot", time(9, 25), job)]

    async def scenario() -> list[list[str]]:
        ticks = [await scheduler.tick(now=_at(9, 31))]
        await asyncio.sleep(0)
        ticks.append(await scheduler.tick(now=_at(9, 32)))
        await asyncio.sleep(0)
        return ticks

    ticks = asyncio.run(scenario())

    assert ticks == [["auction-snapshot"], []]
    assert len(calls) == 1  # 确定性失败不重试
    entry = scheduler._health["auction-snapshot"]
    assert entry["state"] == "error"
    assert entry["error"] == "竞价窗口已结束，未采到竞价数据"
    assert scheduler._done["auction-snapshot"] == date(2026, 11, 20)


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

    async def started(self, *args: object, **kwargs: object) -> int:
        return 1

    async def finished(self, *args: object, **kwargs: object) -> None:
        return None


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


def test_lhb_job_is_configured_as_a_publish_window():
    """龙虎榜是窗口轮询：17:00 起每 5 分钟，到 20:00 收尾（东财盘后陆续发布）。"""
    scheduler = DataScheduler(settings, _Market())  # type: ignore[arg-type]
    lhb = next(job for job in scheduler._jobs if job.name == "lhb")

    assert lhb.at == time(17, 0)
    assert lhb.every == 300.0
    assert lhb.until == time(20, 0)


def test_window_job_polls_every_interval_until_close():
    """窗口内按间隔重试，20:00 收尾那一次跑过就不再触发。

    冷却用的是事件循环的单调时钟（真实只过了几毫秒），测试里抹掉
    `_last_run` 等价于「已经过了 5 分钟」。
    """
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("lhb")
        return {"skipped": "empty"}  # 尚未发布：ok 但没跑完 → 5 分钟后再来

    scheduler = _scheduler()
    scheduler._jobs = [Job("lhb", time(17, 0), _run, every=300.0, until=time(20, 0))]

    async def scenario() -> None:
        assert await scheduler.tick(now=_at(16, 59)) == []
        assert await scheduler.tick(now=_at(17, 0)) == ["lhb"]
        await asyncio.sleep(0.01)
        # 冷却没到：20 秒一轮的 tick 不能真去打东财
        assert await scheduler.tick(now=_at(17, 1)) == []
        # 过了间隔 → 再来一次；尚未发布不算跑完
        scheduler._last_run.pop("lhb", None)
        assert await scheduler.tick(now=_at(19, 25)) == ["lhb"]
        await asyncio.sleep(0.01)
        assert scheduler._done.get("lhb") is None
        # 20:00 收尾那一次
        scheduler._last_run.pop("lhb", None)
        assert await scheduler.tick(now=_at(20, 0)) == ["lhb"]
        await asyncio.sleep(0.01)
        assert scheduler._window_closed == {"lhb": date(2026, 11, 20)}
        # 收尾之后当天不再尝试
        scheduler._last_run.pop("lhb", None)
        assert await scheduler.tick(now=_at(20, 10)) == []

    asyncio.run(scenario())
    assert calls == ["lhb", "lhb", "lhb"]


def test_window_job_stops_once_data_landed():
    """当天一旦落库就停手：后面的时点不再爬东财。"""
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("lhb")
        return {"lhb": {"fact": {"trade_date": "2026-11-20", "records": 3}, "gap": None}}

    scheduler = _scheduler()
    scheduler._jobs = [Job("lhb", time(17, 0), _run, every=300.0, until=time(20, 0))]

    async def scenario() -> None:
        assert await scheduler.tick(now=_at(17, 0)) == ["lhb"]
        await asyncio.sleep(0.01)
        for hour, minute in ((17, 5), (19, 0), (20, 0)):
            scheduler._last_run.pop("lhb", None)
            assert await scheduler.tick(now=_at(hour, minute)) == []

    asyncio.run(scenario())
    assert calls == ["lhb"]


def test_window_job_skipped_on_non_trading_day():
    """非交易日整条调度链都不跑，窗口也不例外。"""

    async def _run() -> dict:
        raise AssertionError("非交易日不应执行")

    scheduler = _scheduler(trading=False)
    scheduler._jobs = [Job("lhb", time(17, 0), _run, every=300.0, until=time(20, 0))]

    assert asyncio.run(scheduler.tick(now=_at(19, 30))) == []


def test_restart_does_not_let_history_swallow_the_publish_window():
    """旧版那条「成功但 fact=null」的 16:10 记录，不能把当天窗口整段吃掉。

    2026-11-25：16:10 空列表被记成跑完，重启后 `_done` 恢复 → 17:00–20:00 一次
    都不试。窗口任务只看库（`lhb_landed`），不信历史结果。
    """
    history = _History({"lhb": {"lhb": {"fact": None, "gap": "尚未发布", "as_of": None}}})
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("lhb")
        return {"skipped": "empty"}

    scheduler = DataScheduler(settings, _Market(), history=history)  # type: ignore[arg-type]
    scheduler._jobs = [Job("lhb", time(17, 0), _run, every=300.0, until=time(20, 0))]

    async def scenario() -> list[str]:
        started = await scheduler.tick(now=_at(19, 30))
        await asyncio.sleep(0.01)
        return started

    assert asyncio.run(scenario()) == ["lhb"]
    assert calls == ["lhb"]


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
