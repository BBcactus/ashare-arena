"""行情数据定时采集：常驻 asyncio 任务，按交易日 + 时点触发落库用例。

设计取舍：
- 只在连续竞价结束后的固定时点跑（盘后数据才最终），进程重启当天会补跑错过的时点；
- 每个任务独立 session + 独立 commit，任务之间的失败互不影响；
- 采集结果幂等（上游 upsert / 先删后插），所以补跑安全；
- 交易日判断走 `EastmoneyCalendarAdapter.get_calendar()`（由指数日线倒推，不硬编码节假日）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, time

from app.core.config import Settings
from app.marketdata.infrastructure.container import MarketDataContainer
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_cn, now_utc

logger = logging.getLogger(__name__)

DEFAULT_INDEXES = ("sh", "sz", "cyb", "kc50", "bj50", "hs300")


@dataclass(frozen=True)
class Job:
    """一个采集任务：`at` 之后当天执行一次。"""

    name: str
    at: time
    run: Callable[[], Awaitable[dict]]


@dataclass(frozen=True)
class IntervalJob:
    """常驻节律任务：每 `seconds` 秒跑一次（与交易日无关，议程/超时/过期都要跑）。"""

    name: str
    seconds: float
    run: Callable[[], Awaitable[object]]


class DataScheduler:
    """行情采集调度器（进程内，单实例）。"""

    def __init__(
        self,
        settings: Settings,
        market: MarketDataContainer,
        *,
        interval_seconds: float = 20.0,
    ) -> None:
        self._settings = settings
        self._market = market
        self._interval = interval_seconds
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._done: dict[str, date] = {}
        self._running: set[str] = set()
        self._calendar_day: tuple[date, bool] | None = None
        self._gate = asyncio.Semaphore(2)  # 采集并发上限，避免把上游/数据库打满
        self._jobs = self._build_jobs()
        self._interval_jobs: list[IntervalJob] = []
        self._last_run: dict[str, float] = {}

    def add_interval_job(
        self, name: str, seconds: float, run: Callable[[], Awaitable[object]]
    ) -> None:
        """注册常驻节律任务（如议程派发 / 唤醒超时代关）。"""
        self._interval_jobs.append(IntervalJob(name, seconds, run))

    def add_daily_job(self, name: str, at: time, run: Callable[[], Awaitable[object]]) -> None:
        """注册「每交易日 `at` 之后跑一次」的任务（如 09:20 记录当日基准权益）。

        `scheduler_force_session=True` 时把时点挪到 00:00，方便本地/测试直接触发。
        """
        if self._settings.scheduler_force_session:
            at = time(0, 0)
        self._jobs.append(Job(name, at, run))

    # -- 生命周期 ---------------------------------------------------------

    async def start(self) -> None:
        if not self._settings.scheduler_enabled or self._task is not None:
            return
        self._task = asyncio.create_task(self._loop(), name="market-scheduler")
        logger.info("行情调度已启动：%d 个任务", len(self._jobs))

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stop.set()
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    def status(self) -> dict:
        """调度状态：任务表 + 今日已跑/在跑。"""
        return {
            "enabled": self._settings.scheduler_enabled,
            "force_session": self._settings.scheduler_force_session,
            "interval_seconds": self._interval,
            "jobs": [{"name": job.name, "at": job.at.strftime("%H:%M")} for job in self._jobs],
            "interval_jobs": [
                {"name": job.name, "seconds": job.seconds} for job in self._interval_jobs
            ],
            "done": {name: day.isoformat() for name, day in self._done.items()},
            "running": sorted(self._running),
            "server_time": now_cn().isoformat(),
        }

    # -- 主循环 -----------------------------------------------------------

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception:
                logger.exception("行情调度本轮失败")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)

    async def tick(self, *, now=None) -> list[str]:
        """跑一轮到点的任务，返回本轮启动的任务名。"""
        moment = now or now_cn()
        day = moment.date()
        started = await self._tick_intervals()
        if not await self._is_trading_day(day):
            return started
        for job in self._jobs:
            if job.name in self._running or self._done.get(job.name) == day:
                continue
            if moment.timetz().replace(tzinfo=None) < job.at:
                continue
            self._running.add(job.name)
            asyncio.create_task(self._run(job, day), name=f"market-job:{job.name}")
            started.append(job.name)
        return started

    async def _tick_intervals(self) -> list[str]:
        """常驻节律任务：按 monotonic 冷却时间触发，与交易日无关。"""
        if not self._interval_jobs:
            return []
        loop_now = asyncio.get_running_loop().time()
        started: list[str] = []
        for job in self._interval_jobs:
            if job.name in self._running:
                continue
            last = self._last_run.get(job.name)
            if last is not None and loop_now - last < job.seconds:
                continue
            self._last_run[job.name] = loop_now
            self._running.add(job.name)
            asyncio.create_task(self._run_interval(job), name=f"agent-job:{job.name}")
            started.append(job.name)
        return started

    async def _run_interval(self, job: IntervalJob) -> None:
        try:
            result = await job.run()
            logger.debug("节律任务完成 %s：%s", job.name, result)
        except Exception:
            logger.exception("节律任务失败 %s", job.name)
        finally:
            self._running.discard(job.name)

    async def _run(self, job: Job, day: date) -> None:
        try:
            async with self._gate:
                fact = await job.run()
            self._done[job.name] = day
            logger.info("采集完成 %s：%s", job.name, fact)
        except Exception:
            logger.exception("采集失败 %s", job.name)
        finally:
            self._running.discard(job.name)

    async def _is_trading_day(self, day: date) -> bool:
        if self._calendar_day and self._calendar_day[0] == day:
            return self._calendar_day[1]
        try:
            calendar = await self._market.calendar.get_calendar()
            ok = calendar.is_trading_day(day) if hasattr(calendar, "is_trading_day") else True
        except Exception:
            logger.warning("交易日历不可用，按交易日处理 %s", day, exc_info=True)
            ok = True
        self._calendar_day = (day, ok)
        return ok

    # -- 任务编排 ---------------------------------------------------------

    def _build_jobs(self) -> list[Job]:
        market = self._market

        async def _pools() -> dict:
            return await self._sync("pools", market, "pools")

        async def _reasons() -> dict:
            return await self._sync("reasons", market, "reasons")

        async def _emotion() -> dict:
            return await self._sync("emotion", market, "emotion")

        async def _minute() -> dict:
            return await self._sync("minute", market, "minute")

        async def _flows() -> dict:
            return await self._sync("flows", market, "flows")

        async def _themes() -> dict:
            return await self._sync("themes", market, "themes")

        async def _seal() -> dict:
            return await self._sync("seal", market, "seal")

        async def _sector() -> dict:
            return await self._sync("sector", market, "sector")

        async def _sector_flow() -> dict:
            return await self._sync("sector-flow", market, "sector-flow")

        async def _members() -> dict:
            return await self._sync("members", market, "members")

        async def _index() -> dict:
            return await self._sync("index", market, "index")

        async def _lhb() -> dict:
            return await self._sync("lhb", market, "lhb")

        jobs = [
            Job("seal:10:00", time(10, 0), _seal),
            Job("seal:11:00", time(11, 0), _seal),
            Job("seal:14:30", time(14, 30), _seal),
            Job("pools", time(15, 5), _pools),
            Job("reasons", time(15, 6), _reasons),
            Job("emotion", time(15, 7), _emotion),
            Job("minute", time(15, 10), _minute),
            Job("flows", time(15, 20), _flows),
            Job("themes", time(15, 21), _themes),
            Job("sector", time(15, 25), _sector),
            Job("index", time(15, 30), _index),
            Job("sector-flow", time(15, 40), _sector_flow),
            Job("members", time(16, 0), _members),
            Job("lhb", time(18, 0), _lhb),
        ]
        if not self._settings.scheduler_force_session:
            return jobs
        # dev 演示：忽略时点，启动即跑（仍按交易日 + 每任务每天一次去重）
        return [Job(job.name, time(0, 0), job.run) for job in jobs]

    async def _sync(self, label: str, market: MarketDataContainer, what: str) -> dict:
        """复用 CLI 的任务表：一条 session 内串行跑该 what 对应的用例。"""
        from scripts.sync_marketdata import run_sync  # 延迟导入，避免运行期循环依赖

        results = await run_sync(
            market,
            [what],
            session_scope=session_scope,
            trade_date=now_cn().date(),
            indexes=DEFAULT_INDEXES,
        )
        logger.debug("采集 %s @ %s", label, now_utc())
        return results
