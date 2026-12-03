"""行情数据定时采集：常驻 asyncio 任务，按交易日 + 时点触发落库用例。

设计取舍：
- 只在连续竞价结束后的固定时点跑（盘后数据才最终）；进程重启只补「当天已过时点、
  且 task_run 里没有成功记录」的任务，**已成功跑过的不再重跑**（2026-11-23 事故：
  内存 `_done` 一重启就丢，当天每个时点都重跑一遍，一次重启打上游几百到几千次）；
- 每个任务独立 session + 独立 commit，任务之间的失败互不影响；
- 采集结果幂等（上游 upsert / 先删后插），所以补跑安全；
- 交易日判断：`TradingCalendar.is_trading_day(d)` 对 `d < today` 走指数日线，
  **今天/未来走离线休市表**（`marketdata/domain/trading_days.is_trading_day`，读
  `holidays.json`）——今天的日线要收盘后才有，只靠日线会把今天判成非交易日，
  采集在交易时段空转（见 docs/time-semantics.md §3「交易日历实现」）；
- 后台「数据接口」页的开关 / 间隔 / daily 时点通过 `is_enabled` / `interval_of` /
  `at_of` 注入，调度器不自己读配置表
  （配置读写只在 system/application/config.py 一处，见 docs/config-and-decoupling.md §六）；
- 每个任务记一份「最近一次」健康记录（result / error / 耗时 / last_success），
  成功率与 P95 的时间序列聚合属优化阶段，本轮不做。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time as time_module
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from app.core.config import Settings
from app.marketdata.domain import index_catalog
from app.marketdata.infrastructure.container import MarketDataContainer
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict, NotFound
from app.shared.kernel.time import combine_cn, now_cn, now_utc
from app.system.domain.task import (
    TRIGGER_MANUAL,
    TRIGGER_SCHEDULE,
    TaskRunWriterPort,
)

logger = logging.getLogger(__name__)

DEFAULT_INDEXES = index_catalog.default_index_keys()
ERROR_TEXT_LIMIT = 500

#: 任务自己声明「本轮没干完、下一 tick 接着来」的跳过原因。
#: 只有**瞬时**原因才续跑：上游还没出数（`empty`）、请求失败（`fetch_failed`）。
#: 窗口外（`outside_auction_window`）与节假日（`non_trading_day`）是确定性的，
#: 重试只会空转，不算没干完。
RETRYABLE_SKIPS = frozenset({"empty", "fetch_failed"})

#: 孤儿 running 行的兜底扫描间隔。启动时已经不看年龄全收一遍，这里的周期扫描只对付
#: 「进程没死、任务却被静默取消（没走收尾）」的行——那种行只有年龄阈值能判出来。
ORPHAN_SWEEP_SECONDS = 1800.0

#: 龙虎榜窗口轮询：17:00 起每 5 分钟试一次，到 20:00 收尾（`Job.every` / `Job.until`）。
#: 东财盘后**陆续**发布，16:10 那一次经常拿到空列表（2026-11-24 实测 19:22 才落库，
#: 11-25 18:10 仍然没有），定死一个时点等于把当天的龙虎榜赌在运气上。
LHB_POLL_SECONDS = 300.0
LHB_WINDOW_END = time(20, 0)


def _error_text(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text if len(text) <= ERROR_TEXT_LIMIT else f"{text[:ERROR_TEXT_LIMIT]}…"


def _needs_another_round(fact: Any) -> bool:
    """任务自己声明「本轮没干完，下一 tick 接着来」。

    - 预算型（日线回补）：`stopped="budget"`。但**必须本轮确有落库进展**才续跑——
      源站整天不可用、一只都没补上时 `inserted=0`，续跑会变成 20s 一次的死循环；
      那种情况落一条 `stopped=budget, inserted=0` 的 task_run 就够查了。
    - 瞬时跳过型（竞价快照）：`skipped` 属于 `RETRYABLE_SKIPS`。竞价窗口 09:25–09:31
      内每 20s 重试一次，窗口一关就返回 `outside_auction_window`（不可重试）自然收敛。
    """
    if not isinstance(fact, dict):
        return False
    if fact.get("stopped") == "budget" and (fact.get("inserted") or 0) > 0:
        return True
    skipped = fact.get("skipped")
    return isinstance(skipped, str) and skipped in RETRYABLE_SKIPS


def _terminal_failure(fact: Any) -> str | None:
    """任务自己声明「这一轮是确定性失败」：task_run 标 error，不让 ok 掩盖。

    与 `_needs_another_round` 互斥：这类失败重试无意义（如竞价窗口已关、
    数据源未配置），所以同时记 `_done`；`failure` 文案直接写进 `task_run.error`。
    """
    if not isinstance(fact, dict):
        return None
    failure = fact.get("failure")
    return failure if isinstance(failure, str) and failure else None


def _fact_of(result: Any) -> Any:
    """从 task_run.result 里取任务事实。

    多数采集任务的结果是 `{"<label>": {"fact": {...}, "gap": ..., "as_of": ...}}`
    （`run_sync` 的包装），`kline-daily` / `auction-snapshot` 等则直接是 fact。
    """
    if not isinstance(result, dict) or len(result) != 1:
        return result
    payload = next(iter(result.values()))
    if isinstance(payload, dict) and isinstance(payload.get("fact"), dict):
        return payload["fact"]
    return result


def _completed_in_history(result: Any) -> bool:
    """task_run 里那条 ok 是否真的把当天这一轮跑完了。

    `ok` 只代表「没有抛异常」，预算用尽后还有 pending、或瞬时 `empty`/`fetch_failed`
    的轮次会继续在下一 tick 重跑。启动恢复 `_done` 时必须沿用同一判定，否则会把
    「没跑完但没报错」误当成已完成，当天再也不补。
    """
    return not _needs_another_round(_fact_of(result))


@dataclass(frozen=True)
class Job:
    """一个采集任务：`at` 之后当天执行一次。

    `slot`：目标时点（`HH:MM`）。目前只有封单快照用——一个任务名固定写一槽，
    补跑时才不会拿"当前时钟"去反推时点（10:00 的任务 21:31 补跑会解析不到任何槽）。

    `every` / `until`：**窗口轮询**（目前只有龙虎榜）。`at` 起每 `every` 秒试一次，
    `until` 之后的第一轮是收尾尝试，跑完当天不再触发。为什么不给 37 个时点各注册
    一个 Job：`task_run` 会被同一天 37 行「空结果」刷满，执行历史反而看不出哪天真缺数据。

    `trading_day_only`：默认 `True`（A 股交易日才跑）。外盘这类跟别人市场日历的任务
    置 `False`——A 股休市它照样收盘，被 A 股日历拦掉就会整段假期停在旧日期。
    """

    name: str
    at: time
    run: Callable[[], Awaitable[dict]]
    slot: str | None = None
    #: 轮询间隔（秒）；None = 只在 `at` 之后跑一次。
    every: float | None = None
    #: 窗口收尾时点；None = 不收尾（配合 `every` 使用）。
    until: time | None = None
    #: 是否只在 A 股交易日运行；False = 非交易日（周末/假期）也跑。
    trading_day_only: bool = True


@dataclass(frozen=True)
class IntervalJob:
    """常驻节律任务：每 `seconds` 秒跑一次（与交易日无关，议程/超时/过期都要跑）。"""

    name: str
    seconds: float
    run: Callable[[], Awaitable[object]]
    due: Callable[[datetime], bool] | None = None


class DataScheduler:
    """行情采集调度器（进程内，单实例）。"""

    def __init__(
        self,
        settings: Settings,
        market: MarketDataContainer,
        *,
        interval_seconds: float = 20.0,
        is_enabled: Callable[[str], bool] | None = None,
        interval_of: Callable[[str, float], float] | None = None,
        at_of: Callable[[str, time], time] | None = None,
        history: TaskRunWriterPort | None = None,
        orphan_sweep_seconds: float = ORPHAN_SWEEP_SECONDS,
    ) -> None:
        self._settings = settings
        self._market = market
        self._interval = interval_seconds
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._orphan_task: asyncio.Task[None] | None = None
        self._orphan_sweep_seconds = orphan_sweep_seconds
        self._done: dict[str, date] = {}
        self._running: set[str] = set()
        self._calendar_day: tuple[date, bool] | None = None
        self._gate = asyncio.Semaphore(2)  # 采集并发上限，避免把上游/数据库打满
        self._jobs = self._build_jobs()
        self._interval_jobs: list[IntervalJob] = []
        self._last_run: dict[str, float] = {}
        #: 窗口轮询任务的收尾日期：`until` 之后那一次跑完就记进来，当天不再触发。
        self._window_closed: dict[str, date] = {}
        # 后台数据接口页注入的开关（None = 全部按 env 默认跑）
        self._is_enabled = is_enabled
        self._interval_of = interval_of
        self._at_of = at_of
        self._health: dict[str, dict[str, Any]] = {}
        self._health_started: dict[str, float] = {}
        # 执行历史（task_run）：None = 只记内存健康（单测/未接库场景）
        self._history = history
        self._run_ids: dict[str, int | None] = {}
        self._trigger: dict[str, str] = {}
        #: 已从 task_run 恢复到 `_done` 的日期；None = 还没成功读过
        self._history_day: date | None = None
        self._history_ready = history is None
        self._history_warned_for: date | None = None

    @property
    def force_session(self) -> bool:
        """后台「立即采集」是否允许跳过 daily 时点（`SCHEDULER_FORCE_SESSION`）。

        只影响 `datasources.run_endpoint` 的手动触发闸门，**不影响自动调度与启动补跑**：
        2026-11-23 之前它还会把每个任务的时点改成 00:00，导致 dev 一启动就全量采集，
        那个行为已移除。
        """
        return bool(self._settings.scheduler_force_session)

    def add_interval_job(
        self, name: str, seconds: float, run: Callable[[], Awaitable[object]],
        *, due: Callable[[datetime], bool] | None = None,
    ) -> None:
        """注册常驻节律任务（如议程派发 / 唤醒超时代关）。"""
        self._interval_jobs.append(IntervalJob(name, seconds, run, due))

    def add_daily_job(self, name: str, at: time, run: Callable[[], Awaitable[object]]) -> None:
        """注册「每交易日 `at` 之后跑一次」的任务（如 09:20 记录当日基准权益）。"""
        self._jobs.append(Job(name, at, run))

    # -- 生命周期 ---------------------------------------------------------

    async def start(self) -> None:
        if not self._settings.scheduler_enabled or self._task is not None:
            return
        # 上个进程若被 kill/重启，在跑的任务会在 task_run 里留下永久的 running。
        # 启动这一刻**没有别的实例在跑**（调度器单实例），所以所有 running 行都是孤儿：
        # `older_than=0` 直接全收。以前用默认的 2 小时阈值，10 分钟前被 kill 的那条
        # 要再等 2 小时才变 error，页面上一直显示「运行中」。
        if self._history is not None:
            await self._history.abandon_running(
                finished_at=now_cn(), older_than=timedelta(0)
            )
            # 恢复「今天已成功跑过」的任务，否则每个 tick 都会把当天时点已过的任务
            # 重新跑一遍（重启一次 = 一次全量采集）。
            await self._ensure_history(now_cn().date())
        self._task = asyncio.create_task(self._loop(), name="market-scheduler")
        # 进程活着、任务却被静默取消（没走收尾）时，只有年龄阈值能判出来 → 周期兜底
        self._orphan_task = asyncio.create_task(
            self._sweep_orphans(), name="scheduler-orphan-sweep"
        )
        logger.info("行情调度已启动：%d 个任务", len(self._jobs))

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stop.set()
        for task in (self._orphan_task, self._task):
            if task is None:
                continue
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._task = None
        self._orphan_task = None

    async def _sweep_orphans(self) -> None:
        """周期兜底：把超过阈值还停在 running 的行收成 error（启动时那次不看年龄）。"""
        while not self._stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self._orphan_sweep_seconds)
            if self._stop.is_set() or self._history is None:
                continue
            await self._history.abandon_running(finished_at=now_cn())

    def status(self) -> dict:
        """调度状态：任务表 + 今日已跑/在跑。"""
        return {
            "enabled": self._settings.scheduler_enabled,
            "force_session": self._settings.scheduler_force_session,
            "interval_seconds": self._interval,
            "jobs": [
                {"name": job.name, "at": self._effective_at(job).strftime("%H:%M")}
                for job in self._jobs
            ],
            "interval_jobs": [
                {
                    "name": job.name,
                    "seconds": self._effective_interval(job),
                }
                for job in self._interval_jobs
            ],
            "done": {name: day.isoformat() for name, day in self._done.items()},
            "running": sorted(self._running),
            "server_time": now_cn().isoformat(),
        }

    def health(self) -> dict[str, dict]:
        """每个任务最近一次结果（`docs/admin-console.md` §3.5 健康看板·基础版）。"""
        return {name: dict(entry) for name, entry in self._health.items()}

    def enabled(self, name: str) -> bool:
        """后台「数据接口」页的开关；未注入 = 沿用 env 默认（全部开）。"""
        return True if self._is_enabled is None else bool(self._is_enabled(name))

    def _effective_interval(self, job: IntervalJob) -> float:
        if self._interval_of is None:
            return job.seconds
        return float(self._interval_of(job.name, job.seconds))

    def _effective_at(self, job: Job) -> time:
        """daily 任务生效时点：后台 `collection.<id>.at` 覆盖 > 注册时点。"""
        if self._at_of is None:
            return job.at
        return self._at_of(job.name, job.at)

    def resume_interval(self, name: str) -> None:
        """恢复暂停的节律任务后从此刻重新计时。

        暂停期间 `_last_run` 停在旧值，直接恢复会让冷却早就「到点」、下一 tick 立刻补跑一轮；
        这里把它推到当前时刻，恢复后先等一个完整间隔。
        """
        if any(job.name == name for job in self._interval_jobs):
            self._last_run[name] = asyncio.get_running_loop().time()

    # -- 健康记录（只记最近一次，进程内） ---------------------------------

    async def _record_start(self, name: str, *, trigger: str = TRIGGER_SCHEDULE) -> None:
        started_at = now_cn()
        self._health_started[name] = time_module.monotonic()
        entry = self._health.setdefault(name, {"name": name, "last_success_at": None})
        entry.update(
            {
                "name": name,
                "state": "running",
                "trigger": trigger,
                "started_at": started_at.isoformat(),
                "finished_at": None,
                "duration_ms": None,
                "result": None,
                "error": None,
            }
        )
        # 历史落库失败不拖垮任务：recorder 自己吞异常并记日志
        self._run_ids[name] = (
            await self._history.started(name, trigger=trigger, started_at=started_at)
            if self._history is not None
            else None
        )

    async def _record_end(
        self, name: str, *, ok: bool, result: Any = None, error: str | None = None
    ) -> dict[str, Any]:
        started = self._health_started.pop(name, None)
        entry = self._health.setdefault(name, {"name": name, "last_success_at": None})
        finished_at = now_cn()
        finished = finished_at.isoformat()
        duration_ms = (
            round((time_module.monotonic() - started) * 1000, 1)
            if started is not None
            else None
        )
        entry.update(
            {
                "name": name,
                "state": "ok" if ok else "error",
                "finished_at": finished,
                "duration_ms": duration_ms,
                "result": result if ok else None,
                "error": error,
            }
        )
        if ok:
            entry["last_success_at"] = finished
        run_id = self._run_ids.pop(name, None)
        if self._history is not None:
            await self._history.finished(
                run_id,
                ok=ok,
                finished_at=finished_at,
                duration_ms=duration_ms,
                result=result,
                error=error,
            )
        return {
            "name": name,
            "ok": ok,
            "duration_ms": entry["duration_ms"],
            "result": entry["result"],
            "error": entry["error"],
        }

    # -- 主循环 -----------------------------------------------------------

    async def _ensure_history(self, day: date) -> bool:
        """把 `day` 当天已成功跑完的任务恢复进 `_done`（启动 / 跨日各一次）。

        返回 False = task_run 读不出来，**不能自动补跑**：把「读不到」当成「今天没跑过」
        正是重启全量采集的老毛病。此时周期任务照跑，日任务等下一轮重试成功再判断。
        """
        if self._history is None:
            return True
        if self._history_ready and self._history_day == day:
            return True
        results = await self._history.successful_results_since(
            since=combine_cn(day, time.min)
        )
        if results is None:
            if self._history_warned_for != day:
                logger.warning(
                    "无法从 task_run 恢复 %s 的已跑任务，自动补跑暂停到读取恢复", day
                )
                self._history_warned_for = day
            return False
        completed = 0
        # 窗口轮询任务（`Job.every`）不看历史结果，只看库：重启后第一轮用
        # `lhb_landed()` 判「今天到底有没有」，代价是一次 index 查询。
        # 为什么不能信历史：旧版本任务成功但 fact 为 null（空列表）也会被记成
        # 「已跑完」，重启后正好把当天窗口整段吃掉——2026-11-25 就是被 16:10 那条
        # 空结果顶掉的。
        window_jobs = {job.name for job in self._jobs if job.every is not None}
        for name, result in results.items():
            if name in window_jobs:
                continue
            if _completed_in_history(result):
                self._done[name] = day
                completed += 1
        self._history_day = day
        self._history_ready = True
        logger.info(
            "补跑去重就绪 %s：%d 个任务当天已成功跑完，其余按已过时点补齐",
            day,
            completed,
        )
        return True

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
        started = await self._tick_intervals(moment)
        # 非交易日只放行 `trading_day_only=False` 的任务（外盘跟的是别人的日历，
        # A 股休市它照常收盘）；`_ensure_history` 照旧要用，否则周末重启会把同一时点
        # 再跑一遍。
        trading_day = await self._is_trading_day(day)
        due_jobs = [job for job in self._jobs if trading_day or not job.trading_day_only]
        if not due_jobs:
            return started
        if not await self._ensure_history(day):
            return started
        for job in due_jobs:
            if job.name in self._running or self._done.get(job.name) == day:
                continue
            if not self.enabled(job.name):
                continue
            time_of_day = moment.timetz().replace(tzinfo=None)
            if time_of_day < self._effective_at(job):
                continue
            if not self._window_due(job, day, time_of_day):
                continue
            self._running.add(job.name)
            asyncio.create_task(self._run(job, day), name=f"market-job:{job.name}")
            started.append(job.name)
        return started

    def _window_due(self, job: Job, day: date, time_of_day: time) -> bool:
        """窗口轮询的到点判定：冷却过了、且当天窗口还没收尾。

        非窗口任务恒 True。窗口任务（`Job.every` 非空）：
        - 上一次尝试距今不足 `every` 秒 → 跳过；
        - 已到 `until` → 这是收尾尝试，跑完记进 `_window_closed`，当天不再触发。
          收尾那次仍拿不到数据也只是「尚未发布」（不抛错、不重试），数据健康页按
          `publish_after=20:00` 转异常。
        """
        if job.every is None:
            return True
        if self._window_closed.get(job.name) == day:
            return False
        if job.until is not None and time_of_day >= job.until:
            self._window_closed[job.name] = day
            return True
        loop_now = asyncio.get_running_loop().time()
        last = self._last_run.get(job.name)
        if last is not None and loop_now - last < job.every:
            return False
        self._last_run[job.name] = loop_now
        return True

    async def _tick_intervals(self, moment: datetime | None = None) -> list[str]:
        """常驻节律任务：按 monotonic 冷却时间触发，与交易日无关。"""
        if not self._interval_jobs:
            return []
        loop_now = asyncio.get_running_loop().time()
        started: list[str] = []
        for job in self._interval_jobs:
            if job.due and not job.due(moment or now_cn()):
                continue
            if job.name in self._running:
                continue
            if not self.enabled(job.name):
                continue
            last = self._last_run.get(job.name)
            if last is not None and loop_now - last < self._effective_interval(job):
                continue
            self._last_run[job.name] = loop_now
            self._running.add(job.name)
            asyncio.create_task(self._run_interval(job), name=f"agent-job:{job.name}")
            started.append(job.name)
        return started

    async def _run_interval(
        self, job: IntervalJob, *, trigger: str = TRIGGER_SCHEDULE
    ) -> dict[str, Any]:
        await self._record_start(job.name, trigger=trigger)
        try:
            result = await job.run()
            logger.debug("节律任务完成 %s：%s", job.name, result)
            return await self._record_end(job.name, ok=True, result=result)
        except asyncio.CancelledError:
            logger.warning("节律任务被取消 %s（进程重启或关闭）", job.name)
            await self._record_end(
                job.name, ok=False, error="CancelledError: 任务被取消（进程重启或关闭）"
            )
            raise
        except Exception as exc:
            logger.exception("节律任务失败 %s", job.name)
            return await self._record_end(job.name, ok=False, error=_error_text(exc))
        finally:
            self._running.discard(job.name)

    async def _run(
        self, job: Job, day: date, *, trigger: str = TRIGGER_SCHEDULE
    ) -> dict[str, Any]:
        await self._record_start(job.name, trigger=trigger)
        try:
            async with self._gate:
                fact = await job.run()
            if _needs_another_round(fact):
                # 没跑完就不记 done：下一 tick（20s 后）从断点接着补。
                # 预算型任务（日线回补）靠这条把「一次 15 分钟」变成「一轮接一轮直到补齐」，
                # 否则 `_done` 一天只放行一次，超出预算的票当天永远补不上。
                logger.info("采集本轮未跑完，下一轮继续 %s：%s", job.name, fact)
            else:
                self._done[job.name] = day
            failure = _terminal_failure(fact)
            if failure is not None:
                logger.error("采集确定性失败 %s：%s", job.name, failure)
                return await self._record_end(
                    job.name, ok=False, result=fact, error=failure
                )
            logger.info("采集完成 %s：%s", job.name, fact)
            return await self._record_end(job.name, ok=True, result=fact)
        except asyncio.CancelledError:
            # 进程重启/关闭会取消在跑的任务：不落 error 的话 task_run 会永远停在 running
            logger.warning("采集被取消 %s（进程重启或关闭）", job.name)
            await self._record_end(
                job.name, ok=False, error="CancelledError: 任务被取消（进程重启或关闭）"
            )
            raise
        except Exception as exc:
            logger.exception("采集失败 %s", job.name)
            return await self._record_end(job.name, ok=False, error=_error_text(exc))
        finally:
            self._running.discard(job.name)

    async def run_now(self, name: str) -> dict[str, Any]:
        """手动触发一次已注册任务（后台「数据接口」页的「立即采集」）。

        与定时触发走同一条 `_run` / `_run_interval`：同样的并发闸门、同样的幂等采集用例、
        同样记健康。日任务跑完记入 `_done`，当天不会再被定时器重复触发。
        """
        job = next((item for item in self._jobs if item.name == name), None)
        interval_job = next((item for item in self._interval_jobs if item.name == name), None)
        if job is None and interval_job is None:
            raise NotFound(
                f"未注册的调度任务：{name}",
                detail={"name": name, "jobs": [item.name for item in self._jobs]},
            )
        if name in self._running:
            raise Conflict(
                f"任务 {name} 正在运行中，请稍后", detail={"name": name}
            )
        self._running.add(name)
        try:
            if job is not None:
                return await self._run(job, now_cn().date(), trigger=TRIGGER_MANUAL)
            assert interval_job is not None
            self._last_run[name] = asyncio.get_running_loop().time()
            return await self._run_interval(interval_job, trigger=TRIGGER_MANUAL)
        finally:
            self._running.discard(name)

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

        async def _sprint() -> dict:
            return await self._sync("sprint", market, "sprint")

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

        def _seal_job(slot: str) -> Callable[[], Awaitable[dict]]:
            """封单快照按槽位各一个任务：时点写死在任务名里，补跑也落到自己那一槽。"""

            async def _run() -> dict:
                return await self._sync("seal", market, "seal", slot=slot)

            return _run

        async def _sector() -> dict:
            return await self._sync("sector", market, "sector")

        async def _sector_flow() -> dict:
            return await self._sync("sector-flow", market, "sector-flow")

        async def _members() -> dict:
            return await self._sync("members", market, "members")

        async def _index() -> dict:
            return await self._sync("index", market, "index")

        async def _lhb() -> dict:
            """龙虎榜：盘后东财陆续发布，17:00–20:00 每 5 分钟轮询一次。

            - 当天数据已在库（本调度器 / 手动 CLI / 历史回补都算）→ 直接跳过，不再爬东财；
            - 拉回来是空列表 → 记一条「尚未发布」的 task_run 让下一槽（5 分钟后）再来，
              **不算失败**（`_needs_another_round` 认 `skipped="empty"`）；
            - 网络 / 解析异常照旧抛出，落成 error。
            """
            result = await self._sync("lhb", market, "lhb", skip_if_landed=True)
            payload = result.get("lhb") if isinstance(result, dict) else None
            if isinstance(payload, dict) and payload.get("fact"):
                return result
            return {
                "skipped": "empty",
                "trade_date": now_cn().date().isoformat(),
                "gap": payload.get("gap") if isinstance(payload, dict) else None,
            }

        async def _seat_stats() -> dict:
            """席位画像：龙虎榜窗口收尾后聚合最近 90 天，刷新评级/标签与别名画像。

            排在 20:05 而不是 19:40：`lhb` 轮询到 20:00 才收尾，早跑会拿不到当天榜单，
            把画像停在昨天；这里只跑一次，跑在窗口之后拿到的就是当天数据。
            """
            result = await market.refresh_lhb_seat_stats.execute()
            payload = result.to_dict()
            logger.info("席位画像刷新 %s", payload.get("fact") or payload.get("gap"))
            return payload

        async def _pool_flow() -> dict:
            return await self._sync("pool-flow", market, "pool-flow")

        async def _overseas() -> dict:
            return await self._sync("overseas", market, "overseas")

        async def _margin() -> dict:
            return await self._sync("margin", market, "margin")

        async def _share_capital() -> dict:
            return await self._sync("float-shares", market, "float-shares")

        jobs = [
            # 每槽一个任务名：`seal:10:00` 只管 10:00 那一槽，补跑不串槽
            Job("seal:10:00", time(10, 0), _seal_job("10:00"), slot="10:00"),
            Job("seal:11:00", time(11, 0), _seal_job("11:00"), slot="11:00"),
            Job("seal:13:30", time(13, 30), _seal_job("13:30"), slot="13:30"),
            Job("seal:14:30", time(14, 30), _seal_job("14:30"), slot="14:30"),
            Job("seal:15:00", time(15, 0), _seal_job("15:00"), slot="15:00"),
            Job("pools", time(15, 5), _pools),
            # 强势股池 15:05 定格：紧接着三池落一份，`/market/sprint-pool` 盘后才有库可读
            Job("sprint-pool", time(15, 6), _sprint),
            Job("reasons", time(15, 6), _reasons),
            Job("emotion", time(15, 7), _emotion),
            Job("minute", time(15, 10), _minute),
            # 流通股本（换手率的分母）：必须早于 15:30 的日线定格——盘后第一次读 `/market/ranking`
            # 就要能算换手率，晚于定格会出现「日线有了、分母还没有」的空窗
            Job("float-shares", time(15, 15), _share_capital),
            Job("flows", time(15, 20), _flows),
            Job("themes", time(15, 21), _themes),
            Job("sector", time(15, 25), _sector),
            Job("index", time(15, 30), _index),
            Job("sector-flow", time(15, 40), _sector_flow),
            Job("members", time(16, 0), _members),
            # 东财龙虎榜盘后陆续发布（19:20 左右才稳定）：17:00 起每 5 分钟轮询到 20:00，
            # 当天一旦落库就停。20:00 仍没有 → 数据健康页亮异常。
            Job("lhb", time(17, 0), _lhb, every=LHB_POLL_SECONDS, until=LHB_WINDOW_END),
            # 席位画像：LHB 轮询 20:00 收尾后聚合 90 天，写 lhb_seat_stats + 别名画像标签
            Job("seat-stats", time(20, 5), _seat_stats),
            # 池内资金流：吃当天已落库的池子(15:05)/个股资金流(15:20)/板块资金流(15:40)/成分(16:00)
            Job("pool-flow", time(16, 15), _pool_flow),
            # 外盘日线：美股收盘后任意时点都能拿到最近一根已收盘的日线，排在 A 股采集之后。
            # 跟的是美/亚/欧的日历，不受 A 股交易日历限制（`trading_day_only=False`）：
            # 美股周五（半日市）收盘在北京 11-28 02:00，周末不跑就得到下周一 16:20 才入库，
            # 整个周末「外盘」卡片停在 11-25（实测：美股三只 11-25，亚欧七只已是 11-27）。
            Job("overseas", time(16, 20), _overseas, trading_day_only=False),
            # 两融 T+1 发布：16:25 取到的「最新一行」就是昨天（或上一交易日）那行；
            # 排在 16:30 的 data-freshness 只读守卫之前，让守卫读到的是已完成的两融写入（同点触发顺序不确定）
            Job("margin", time(16, 25), _margin),
        ]
        return jobs

    async def _sync(
        self,
        label: str,
        market: MarketDataContainer,
        what: str,
        *,
        slot: str | None = None,
        skip_if_landed: bool = False,
    ) -> dict:
        """复用 CLI 的任务表：一条 session 内串行跑该 what 对应的用例。

        `skip_if_landed`：当天数据已在库就跳过（不重复爬上游），只有窗口轮询的
        龙虎榜用得到，见 `SyncLhb.execute`。
        """
        from scripts.sync_marketdata import run_sync  # 延迟导入，避免运行期循环依赖

        try:
            results = await run_sync(
                market,
                [what],
                session_scope=session_scope,
                trade_date=now_cn().date(),
                indexes=DEFAULT_INDEXES,
                seal_slot=slot,
                skip_if_landed=(what,) if skip_if_landed else (),
            )
        except Exception as exc:
            # P3.3：抛到调度器的异常同样要落缺口，否则「全源失败」只剩 task_run 里一行。
            recorder = getattr(market, "gap_recorder", None)
            if recorder is not None:
                from app.marketdata.domain.gap import classify_error

                await recorder.record(
                    trade_date=now_cn().date(),
                    data_point=what,
                    error_type=classify_error(str(exc)),
                    detail={"error": str(exc), "served_from": "scheduled_sync"},
                )
            raise
        logger.debug("采集 %s @ %s", label, now_utc())
        return results
