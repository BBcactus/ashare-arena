"""行情采集调度器的时点/去重/交易日逻辑（纯内存，不连库不联网）。"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta

from app.competition.application.contest_autonomy import SKIP_BEFORE_REFLECT
from app.core.config import settings
from app.shared.kernel.time import CN_TZ, now_cn
from app.system.application.scheduler import DataScheduler, Job, _needs_another_round
from app.system.domain.task import (
    DAILY_RETRY_BACKOFF_SECONDS,
    DAILY_RETRY_MAX_ATTEMPTS_PER_DAY,
    KIND_DAILY,
    next_run_at,
    weekly_retry_backoff,
)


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


def test_invalid_auction_rows_are_retried_within_window():
    """竞价全批脏行是瞬时状态：不记 done，下一 tick（窗口内）再试。

    否则 09:25 第一抓若恰好全是脏行，任务当天直接收敛，09:31 的
    `window_missed` 也不会再触发，缺口表里什么都看不到。
    """
    assert _needs_another_round({"skipped": "invalid_rows"})


def test_fact_of_keeps_single_key_direct_fact():
    """单键的**直接 fact**（`{"skipped":"empty"}`）不能被当成 wrapper 解包成裸值。"""
    from app.system.application.scheduler import _completed_in_history, _fact_of

    fact = {"skipped": "empty"}
    assert _fact_of(fact, "auction-snapshot") == fact
    assert _completed_in_history(fact, "auction-snapshot") is False


def test_force_session_does_not_move_job_times():
    """`scheduler_force_session` 只放开后台手动触发，不能改自动调度的时点。

    2026-11-23 事故：这个开关会把所有 Job 挪到 00:00，dev 一重启就全量采集。
    """
    forced = settings.model_copy(update={"scheduler_force_session": True})
    scheduler = DataScheduler(forced, _Market())  # type: ignore[arg-type]
    assert scheduler._jobs
    assert {job.at for job in scheduler._jobs} != {time(0, 0)}
    assert next(job for job in scheduler._jobs if job.name == "seal:10:00").at == time(10, 0)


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

    async def successful_result_variants(self, *, since, task_names):
        return {name: [] for name in task_names}

    async def attempt_times_since(self, *, since, task_names):
        return {name: [] for name in task_names}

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


def test_sector_flow_job_is_configured_as_a_retry_window():
    """补单#2：sector-flow 配成 15:40–17:00 每 5 分钟的续跑窗口。

    全失败轮（skipped=fetch_failed）与部分未齐轮（budget+inserted>0）都靠这个
    时窗收敛：窗口关（`_window_closed`）当天不再排——不是 20 秒一轮的死循环。
    """
    scheduler = DataScheduler(settings, _Market())  # type: ignore[arg-type]
    flow = next(job for job in scheduler._jobs if job.name == "sector-flow")

    assert flow.at == time(15, 40)
    assert flow.every == 300.0
    assert flow.until == time(17, 0)


def test_all_fail_round_retries_in_window_and_closes():
    """补单#2 机制证明：全失败续跑态在窗口内按 5 分钟节奏重试、窗口关即收敛。"""
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("flow")
        return {"sector-flow": {"fact": {"skipped": "fetch_failed", "inserted": 0, "gap_count": 3}}}

    scheduler = _scheduler()
    scheduler._jobs = [
        Job("sector-flow", time(15, 40), _run, every=300.0, until=time(17, 0))
    ]

    async def scenario() -> None:
        assert await scheduler.tick(now=_at(15, 40)) == ["sector-flow"]
        await asyncio.sleep(0.01)
        assert scheduler._done.get("sector-flow") is None
        # 20 秒一轮的普通 tick 被 5 分钟冷却挡住（不是整天每 20 秒重排）
        assert await scheduler.tick(now=_at(15, 41)) == []
        scheduler._last_run.pop("sector-flow", None)  # 模拟过了 5 分钟
        assert await scheduler.tick(now=_at(15, 46)) == ["sector-flow"]
        await asyncio.sleep(0.01)
        # 窗口收尾轮跑完即封闭，当天不再排——有界收敛
        scheduler._last_run.pop("sector-flow", None)
        assert await scheduler.tick(now=_at(17, 0)) == ["sector-flow"]
        await asyncio.sleep(0.01)
        assert scheduler._window_closed.get("sector-flow") == date(2026, 11, 20)
        scheduler._last_run.pop("sector-flow", None)
        assert await scheduler.tick(now=_at(17, 30)) == []

    asyncio.run(scenario())
    assert calls == ["flow", "flow", "flow"]


def test_window_closing_round_incomplete_records_error_terminal():
    """第 3 轮评审 P2：窗口收尾轮仍未完成，最后一条 task_run 不许记 ok=True。

    旧行为 `_terminal_failure` 只认 `fact["failure"]`，`fetch_failed` 属可续跑态，
    整窗全失败时健康页/任务历史最后一条是「成功」，运维自动判据假绿。修法只动
    收尾轮：窗口内中间轮仍按原样记成功（续跑靠下一轮，不是靠 error）。
    """
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("flow")
        return {
            "sector-flow": {
                "fact": {"skipped": "fetch_failed", "inserted": 0, "gap_count": 3}
            }
        }

    scheduler = _scheduler()
    scheduler._jobs = [
        Job("sector-flow", time(15, 40), _run, every=300.0, until=time(17, 0))
    ]

    async def scenario() -> None:
        assert await scheduler.tick(now=_at(15, 40)) == ["sector-flow"]
        await asyncio.sleep(0.01)
        # 窗口内中间轮：未完成不算失败（续跑语义），维持原样。
        assert scheduler._health["sector-flow"]["state"] == "ok"
        scheduler._last_run.pop("sector-flow", None)
        # 17:00 收尾轮：仍未完成 → 显式终态。
        assert await scheduler.tick(now=_at(17, 0)) == ["sector-flow"]
        await asyncio.sleep(0.01)
        health = scheduler._health["sector-flow"]
        assert health["state"] == "error", (
            "收尾轮全失败仍记 ok（注入回旧 _run 时此断言红）"
        )
        assert "fetch_failed" in (health["error"] or ""), "error 没带上可定位的续跑态"
        assert scheduler._done.get("sector-flow") is None, "收尾失败不该记 done"
        scheduler._last_run.pop("sector-flow", None)
        assert await scheduler.tick(now=_at(17, 30)) == []  # 过窗仍不重排（不许回退）

    asyncio.run(scenario())
    assert calls == ["flow", "flow"]  # 恰两轮：窗口一次 + 收尾一次


def test_window_job_midway_success_keeps_ok_and_stops_polling():
    """第 3 轮评审 P2 对照：中途补齐的轮次按原样记成功，且当天不再重复爬上游。"""
    facts = [
        {"skipped": "fetch_failed", "inserted": 0},
        {"skipped": None, "inserted": 12},
    ]
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("flow")
        return {"sector-flow": {"fact": facts[min(len(calls) - 1, 1)]}}

    scheduler = _scheduler()
    scheduler._jobs = [
        Job("sector-flow", time(15, 40), _run, every=300.0, until=time(17, 0))
    ]

    async def scenario() -> None:
        assert await scheduler.tick(now=_at(15, 40)) == ["sector-flow"]
        await asyncio.sleep(0.01)
        scheduler._last_run.pop("sector-flow", None)
        assert await scheduler.tick(now=_at(16, 30)) == ["sector-flow"]
        await asyncio.sleep(0.01)
        health = scheduler._health["sector-flow"]
        assert health["state"] == "ok" and health["result"] is not None
        assert scheduler._done.get("sector-flow") == date(2026, 11, 20)
        scheduler._last_run.pop("sector-flow", None)
        # 已 done：17:00 的收尾轮不再触发，上游不会被重复爬。
        assert await scheduler.tick(now=_at(17, 0)) == []
        assert await scheduler.tick(now=_at(17, 30)) == []

    asyncio.run(scenario())
    assert calls == ["flow", "flow"]


def test_run_now_bypasses_closed_window_after_hours():
    """第 3 轮评审 R5：窗口 job 关窗后自动 tick 不再重排，但手动「立即采集」必须真跑。

    发作场景：上游 18 点才恢复（当天），运维手动补跑 sector-flow（17:00 关窗）/
    lhb（20:00 关窗）——若 `run_now` 被 `_window_closed` 拦住，就是「以为跑了其实
    被静默跳过」。实测语义（回归钉，非本轮改出的行为）：`_window_closed`/冷却只在
    `tick` 的 `_window_due` 一处消费，`run_now` 无窗口闸；注入「run_now 过窗返回
    skipped」时本用例红（①）。手动跑也不得反向放宽窗口——关窗状态保留、续跑态
    轮不记 done，当天自动 tick 依旧不触发（②）。
    """
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("manual")
        return {"sector-flow": {"fact": {"skipped": "fetch_failed", "inserted": 0}}}

    scheduler = _scheduler()
    scheduler._jobs = [
        Job("sector-flow", time(15, 40), _run, every=300.0, until=time(17, 0))
    ]
    # run_now 用真实 `now_cn()` 取当天，这里同口径（生产即「当天 17:00 关窗、18:00 手动」）。
    today = now_cn().date()
    scheduler._window_closed["sector-flow"] = today

    async def scenario() -> None:
        # ① 过窗手动：真跑、返回可判定结果（ok/result），不是静默 skip。
        outcome = await scheduler.run_now("sector-flow")
        assert outcome["ok"] is True, f"手动触发未走真跑：{outcome}"
        assert outcome["result"] == {
            "sector-flow": {"fact": {"skipped": "fetch_failed", "inserted": 0}}
        }, "run_now 没有把作业结果原样带回，运维无从判定"
        assert calls == ["manual"], "关窗后 run_now 被静默跳过（R5 发作形态）"
        # ② 关窗状态不因手动而放宽：续跑态轮不记 done，当天自动 tick 仍被窗口挡住。
        assert scheduler._window_closed.get("sector-flow") == today
        assert scheduler._done.get("sector-flow") is None
        scheduler._last_run.pop("sector-flow", None)  # 抹掉冷却，只留窗口判据
        evening = datetime.combine(today, time(18, 0), tzinfo=CN_TZ)
        assert await scheduler.tick(now=evening) == []

    asyncio.run(scenario())
    assert calls == ["manual"]  # tick 没有第二下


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


def test_wrapped_lhb_partial_round_keeps_polling_window_open():
    """G-0（C 片第 2 轮，P1）：`run_sync` 包装返回必须解包后再喂续跑判据。

    `_lhb`（scheduler.py :1111-1114）在 fact 为真时原样返回
    `{"lhb": ToolResult.to_dict()}`；`_needs_another_round` 只读顶层
    `stopped`/`skipped`，包装层的 `fetch_failed` 不可见 → 首轮就记 `_done`，
    17:00–20:00 窗口轮询名存实亡（C 片 F1 的 partial 续跑正靠它）。启动恢复
    `_completed_in_history` 早已用 `_fact_of` 解包，`_run` 实时链路要同口径。
    """
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("lhb")
        return {
            "lhb": {
                "fact": {
                    "skipped": "fetch_failed",
                    "partial_reports": ["detail"],
                    "trade_date": "2026-11-20",
                },
                "gap": "三报表未全部翻页取尽",
                "evidence": "东财 datacenter",
                "as_of": None,
            }
        }

    scheduler = _scheduler()
    scheduler._jobs = [Job("lhb", time(17, 0), _run, every=300.0, until=time(20, 0))]

    async def scenario() -> None:
        assert await scheduler.tick(now=_at(17, 0)) == ["lhb"]
        await asyncio.sleep(0.01)
        assert scheduler._done.get("lhb") is None
        scheduler._last_run.pop("lhb", None)
        assert await scheduler.tick(now=_at(17, 5)) == ["lhb"]
        await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert calls == ["lhb", "lhb"]


def test_wrapped_sector_flow_budget_round_resumes_next_tick():
    """G-0 同一条路：`{"sector-flow": {"fact": {"stopped": "budget", "inserted": 3}}}`。

    C 片 F7 让 `SyncSectorFlowHistory` 部分失败回 budget 形态，`_sync` 原样返回
    `run_sync` 的 `{label: to_dict()}` 包装；解包前首轮就记 done、当天不再补，
    解包后：budget+进展 → 下一 tick 续跑，取尽（stopped=None）→ 当天记 done。
    """
    phases = [
        {"sector-flow": {"fact": {"stopped": "budget", "inserted": 3, "gap_count": 2}}},
        {"sector-flow": {"fact": {"stopped": None, "inserted": 1, "gap_count": 0}}},
    ]
    calls: list[int] = []

    async def _run() -> dict:
        calls.append(len(calls))
        return phases[min(len(calls) - 1, len(phases) - 1)]

    scheduler = _scheduler()
    scheduler._jobs = [Job("sector-flow", time(15, 40), _run)]

    async def scenario() -> None:
        assert await scheduler.tick(now=_at(15, 40)) == ["sector-flow"]
        await asyncio.sleep(0.01)
        assert scheduler._done.get("sector-flow") is None
        assert await scheduler.tick(now=_at(15, 41)) == ["sector-flow"]
        await asyncio.sleep(0.01)
        assert await scheduler.tick(now=_at(15, 42)) == []

    asyncio.run(scenario())
    assert calls == [0, 1]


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


# ---------------------------------------------------------------- 低频静态数据（weekly）


def _on(year: int, month: int, day: int, hour: int = 15, minute: int = 15) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=CN_TZ)


class _DaysCalendar:
    def __init__(self, days: set[date]) -> None:
        self.days = days

    def is_trading_day(self, day: date) -> bool:
        return day in self.days


class _DaysAdapter:
    def __init__(self, days: set[date]) -> None:
        self._calendar = _DaysCalendar(days)

    async def get_calendar(self) -> _DaysCalendar:
        return self._calendar


class _DaysMarket:
    def __init__(self, days: set[date]) -> None:
        self.calendar = _DaysAdapter(days)


def test_weekly_job_runs_once_per_week():
    """本周成功一次后，后续交易日不再跑（不是「只看今天是不是周一」）。"""
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {}

    scheduler = _scheduler()
    scheduler._jobs = [Job("float-shares", time(15, 15), _run, weekly=True)]

    async def scenario() -> None:
        assert await scheduler.tick(now=_on(2026, 11, 23, 15, 14)) == []
        assert await scheduler.tick(now=_on(2026, 11, 23)) == ["float-shares"]
        await asyncio.sleep(0)
        assert scheduler._week_done["float-shares"] == date(2026, 11, 23)
        for day in (24, 25, 26, 27):
            assert await scheduler.tick(now=_on(2026, 11, day)) == []

    asyncio.run(scenario())
    assert calls == ["ran"]


def test_weekly_job_retries_within_week_after_failure():
    """周一失败 → 周二补跑成功 → 周三到周五跳过；周末结束前不会等到下一周。"""
    attempts = 0

    async def _run() -> dict:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("upstream boom")
        return {"members": {"fact": {"partial": False, "rows": 10}, "gap": None}}

    scheduler = DataScheduler(
        settings,
        _Market(),  # type: ignore[arg-type]
        weekly_retry_seconds=0,
    )
    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    async def scenario() -> None:
        assert await scheduler.tick(now=_on(2026, 11, 23, 16, 0)) == ["members"]
        await asyncio.sleep(0.01)
        assert scheduler._week_done == {}  # 失败不写完成
        assert await scheduler.tick(now=_on(2026, 11, 24, 16, 0)) == ["members"]
        await asyncio.sleep(0.01)
        assert scheduler._week_done["members"] == date(2026, 11, 23)
        for day in (25, 26, 27):
            assert await scheduler.tick(now=_on(2026, 11, day, 16, 0)) == []

    asyncio.run(scenario())
    assert attempts == 2


def test_weekly_job_runs_after_midweek_deployment():
    """周中首次部署/进程周一不在：本周尚无成功记录，周三也应当补跑。"""
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {"members": {"fact": {"partial": False, "rows": 10}, "gap": None}}

    scheduler = _scheduler()
    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    async def scenario() -> None:
        assert await scheduler.tick(now=_on(2026, 11, 25, 16, 0)) == ["members"]
        await asyncio.sleep(0)
        assert await scheduler.tick(now=_on(2026, 11, 26, 16, 0)) == []

    asyncio.run(scenario())
    assert calls == ["ran"]


def test_weekly_partial_result_is_not_marked_done_and_retries():
    """部分板块失败：本轮不写完成标记，本周内再试；完整后才停。"""
    attempts = 0

    async def _run() -> dict:
        nonlocal attempts
        attempts += 1
        partial = attempts == 1
        return {
            "members": {
                "fact": {
                    "partial": partial,
                    "gaps": ["BK1: timeout"] if partial else [],
                    "gap_count": 1 if partial else 0,
                },
                "gap": None,
            }
        }

    scheduler = DataScheduler(
        settings, _Market(), weekly_retry_seconds=0  # type: ignore[arg-type]
    )
    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    async def scenario() -> None:
        assert await scheduler.tick(now=_on(2026, 11, 23, 16, 0)) == ["members"]
        await asyncio.sleep(0.01)
        assert scheduler._week_done == {}
        assert scheduler._done.get("members") is None
        # 冷却 0：同日下一 tick 再来一次，这次完整
        assert await scheduler.tick(now=_on(2026, 11, 23, 16, 1)) == ["members"]
        await asyncio.sleep(0.01)
        assert scheduler._week_done["members"] == date(2026, 11, 23)
        assert await scheduler.tick(now=_on(2026, 11, 24, 16, 0)) == []

    asyncio.run(scenario())
    assert attempts == 2


class _WeekHistory:
    """今天没有成功记录，但本周一有一条成功的周更记录。"""

    def __init__(self) -> None:
        self.week_results = {
            "members": {
                "members": {"fact": {"partial": False, "rows": 10}, "gap": None}
            }
        }

    async def abandon_running(self, **kwargs) -> int:
        return 0

    async def successful_results_since(self, *, since):
        if since.date() == date(2026, 11, 23):
            return self.week_results
        return {}

    async def successful_result_variants(self, *, since, task_names):
        if since.date() == date(2026, 11, 23):
            return {name: [self.week_results[name]] for name in task_names if name in self.week_results}
        return {}

    async def attempt_times_since(self, *, since, task_names):
        return {name: [] for name in task_names}

    async def started(self, *args, **kwargs) -> int:
        return 1

    async def finished(self, *args, **kwargs) -> None:
        return None


def test_weekly_job_skips_when_history_says_succeeded_this_week():
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {}

    scheduler = DataScheduler(
        settings, _Market(), history=_WeekHistory()  # type: ignore[arg-type]
    )
    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    assert asyncio.run(scheduler.tick(now=_on(2026, 11, 24, 16, 0))) == []
    assert calls == []


def test_static_data_jobs_are_weekly_but_daily_jobs_are_not():
    scheduler = DataScheduler(settings, _Market())  # type: ignore[arg-type]
    jobs = {job.name: job for job in scheduler._jobs}

    # S1：证券主数据 + ST 历史从周更改成日更（15:06）；盘前 08:30 单独刷 ST。
    assert jobs["float-shares"].weekly is False
    assert jobs["float-shares"].at == time(15, 6)
    assert jobs["security-status"].weekly is False
    assert jobs["security-status"].at == time(8, 30)
    assert jobs["members"].weekly is True
    # 其余日更任务不受影响
    assert jobs["sector"].weekly is False
    assert jobs["sector-flow"].weekly is False
    # 后台任务页据此计算「下一次真实执行日」
    status = {item["name"]: item for item in scheduler.status()["jobs"]}
    assert status["float-shares"]["weekly"] is False
    assert status["float-shares"]["week_done"] is False
    assert status["float-shares"]["retry_wait_seconds"] is None
    assert status["security-status"]["weekly"] is False
    assert status["members"]["weekly"] is True
    assert status["members"]["week_done"] is False
    # 本周未成功：页面按退避冷却算重试时间（没有历史失败时是首档 30 分钟）
    assert status["members"]["retry_wait_seconds"] == 1800
    assert status["sector"]["retry_wait_seconds"] is None
    assert status["sector"]["weekly"] is False
    # 外盘跟的是别人的日历：状态里必须带 trading_day_only=False，展示层据此不套
    # 「下一个 A 股交易日」规则。
    for name in (
        "overseas:eu",
        "overseas:us",
        "overseas:asia",
        "overseas:hk",
        "overseas:catchup",
    ):
        assert status[name]["trading_day_only"] is False
    assert status["sector"]["trading_day_only"] is True


def test_manual_run_ignores_weekly_gate():
    """今天本周已成功、tick 会拦下时，后台「立即采集」仍应能跑。"""
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {"ok": True}

    scheduler = DataScheduler(
        settings, _DaysMarket({date(2026, 11, 23), date(2026, 11, 24)})  # type: ignore[arg-type]
    )
    scheduler._jobs = [Job("float-shares", time(15, 15), _run, weekly=True)]

    async def scenario() -> list[str]:
        assert await scheduler.tick(now=_on(2026, 11, 23, 15, 15)) == ["float-shares"]
        await asyncio.sleep(0)
        # 周二 tick 会被 weekly gate 拦下（本周已成功），证明前提成立
        return await scheduler.tick(now=_on(2026, 11, 24, 15, 15))

    assert asyncio.run(scenario()) == []
    result = asyncio.run(scheduler.run_now("float-shares"))

    assert result["ok"] is True
    assert calls == ["ran", "ran"]


# ---------------------------------------------------------------- 周更：全失败 / 重试退避 / 历史


def _weekly_history(results: dict[str, list[object]]):
    """按 `since`（本周一零点）返回该任务的若干次成功结果；非本周返回 {}。"""

    class _Port:
        async def abandon_running(self, **kwargs) -> int:
            return 0

        async def started(self, *args, **kwargs) -> int:
            return 1

        async def finished(self, *args, **kwargs) -> None:
            return None

        async def successful_results_since(self, *, since):
            return {}

        async def successful_result_variants(self, *, since, task_names):
            if since.date() == date(2026, 11, 23):
                return {name: list(items) for name, items in results.items()}
            return {}

        async def attempt_times_since(self, *, since, task_names):
            # 尝试次数直接来自每条 result 的 `as_of`（error 行在真库里是 started_at）
            out: dict[str, list[datetime]] = {name: [] for name in task_names}
            for name, items in results.items():
                for item in items:
                    payload = next(iter(item.values())) if isinstance(item, dict) and len(item) == 1 else None
                    raw = payload.get("as_of") if isinstance(payload, dict) else None
                    if not isinstance(raw, str):
                        continue
                    at = datetime.fromisoformat(raw)
                    if at >= since:
                        out.setdefault(name, []).append(at)
            return out

    return _Port()


def test_weekly_total_failure_does_not_mark_week_done():
    """上游全挂返回 missing（fact=None + gap）不算完成：本周内还要重试，不能锁死一周。"""
    async def _run() -> dict:
        return {"members": {"fact": None, "gap": "BK1: 502；BK2: 502"}}

    scheduler = DataScheduler(
        settings, _Market(), weekly_retry_seconds=0  # type: ignore[arg-type]
    )
    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    async def scenario() -> list[str]:
        assert await scheduler.tick(now=_on(2026, 11, 23, 16, 0)) == ["members"]
        await asyncio.sleep(0.01)
        assert scheduler._week_done == {}
        assert scheduler._done.get("members") is None
        return await scheduler.tick(now=_on(2026, 11, 23, 16, 1))

    assert asyncio.run(scenario()) == ["members"]


def test_weekly_history_total_failure_does_not_restore_week_done():
    scheduler = DataScheduler(
        settings,
        _Market(),  # type: ignore[arg-type]
        history=_weekly_history({"members": [{"members": {"fact": None, "gap": "all down"}}]}),  # type: ignore[arg-type]
    )
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {"members": {"fact": {"partial": False}, "gap": None}}

    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    assert asyncio.run(scheduler.tick(now=_on(2026, 11, 24, 16, 0))) == ["members"]
    assert calls == ["ran"]


def test_weekly_multi_payload_without_matching_name_is_conservative():
    """多键且无一个键匹配 job 名：任一 `fact=None+gap` / partial 即未完成，不默认成功。"""
    from app.system.application.scheduler import _weekly_missing, _weekly_partial

    missing = {
        "alpha": {"fact": None, "gap": "down"},
        "beta": {"fact": {"partial": False}, "gap": None},
    }
    assert _weekly_missing(missing, "members") is True
    assert _weekly_partial(missing, "members") is False

    partial = {
        "alpha": {"fact": {"partial": True}, "gap": None},
        "beta": {"fact": {"partial": False}, "gap": None},
    }
    assert _weekly_missing(partial, "members") is False
    assert _weekly_partial(partial, "members") is True

    # 未命中但只有一个 payload：用它（历史单键行 / 任务名与结果键不一致）
    assert _weekly_missing({"other": {"fact": None, "gap": "x"}}, "members") is True


def test_payload_of_resolves_job_name_aliases():
    """job 名与结果键不一致时按别名取 payload（`sprint-pool`→`sprint`、槽位名去后缀）。"""
    from app.system.application.scheduler import (
        _payload_of,
        _weekly_missing,
        _weekly_partial,
    )

    sprint = {"fact": {"partial": True}, "gap": None}
    seal = {"fact": {"written": 5}, "gap": None}
    multi = {
        "sprint": sprint,
        "seal": seal,
        "sector-local-history": {"fact": None, "gap": "aux"},
    }

    assert _payload_of(multi, "sprint-pool") is sprint
    assert _payload_of(multi, "seal:10:00") is seal
    assert _weekly_partial(multi, "sprint-pool") is True
    assert _weekly_missing(multi, "seal:10:00") is False

    # `kline-daily` 的 job 在 main.py 里直接返回 `collect_daily_kline` 的扁平 fact
    # （键是 inserted/pending/stopped/sector_local_history），**没有** `kline` 键；
    # 旧别名 `kline-daily`→`kline` 是死代码，已删除。扁平 fact 必须原样交给
    # `_needs_another_round` 判定「预算用尽」，不能因为多一个键就当成包装解包。
    from app.system.application.scheduler import _completed_in_history

    flat = {
        "inserted": 3,
        "pending": 100,
        "stopped": "budget",
        "sector_local_history": {"rows": 1, "gaps": []},
    }
    assert _payload_of(flat, "kline-daily") is None
    assert _completed_in_history(flat, "kline-daily") is False


def test_weekly_members_two_key_missing_is_not_done_and_retries():
    """`run_sync(["members"])` 的真实形状是两个键：members 全挂时仍必须视为未完成。

    `sector-local-history` 是 members/kline 的辅助任务，结果里多一个键不能把
    members 的 `fact=None + gap` 洗成「单键之外的东西」——旧实现只看 `len==1`，
    会直接把这轮当成功、写 `_week_done`，本周再也不重试。
    """

    async def _run() -> dict:
        return {
            "members": {"fact": None, "gap": "BK1: 502；BK2: 502"},
            "sector-local-history": {"fact": {"rows": 3, "gaps": []}, "gap": None},
        }

    scheduler = DataScheduler(
        settings, _Market(), weekly_retry_seconds=0  # type: ignore[arg-type]
    )
    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    async def scenario() -> list[str]:
        assert await scheduler.tick(now=_on(2026, 11, 23, 16, 0)) == ["members"]
        await asyncio.sleep(0.01)
        assert scheduler._week_done == {}
        assert scheduler._done.get("members") is None
        return await scheduler.tick(now=_on(2026, 11, 23, 16, 1))

    assert asyncio.run(scenario()) == ["members"]


def test_weekly_members_two_key_ok_with_aux_failure_is_done():
    """按 job 选对应键：members 成功即完成，辅助键失败不阻塞周更。

    明确策略：`_fact_of` / `_weekly_*` 按 job 名取 payload（`members`），
    不再要求「结果必须单键」；辅助键 `sector-local-history` 的失败只影响它自己。

    后半段注入故障：同一两键形状里 members 自己 `partial=True` 时，必须判未完成、
    不写新一周的 `_week_done`——旧实现（只认单键）会把多键结果当「非 partial」放行。
    """
    mode = {"partial": False}

    async def _run() -> dict:
        return {
            "members": {"fact": {"partial": mode["partial"], "rows": 10}, "gap": None},
            "sector-local-history": {"fact": None, "gap": "kline 全日失败"},
        }

    scheduler = DataScheduler(
        settings, _Market(), weekly_retry_seconds=0  # type: ignore[arg-type]
    )
    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    async def scenario() -> list[str]:
        assert await scheduler.tick(now=_on(2026, 11, 23, 16, 0)) == ["members"]
        await asyncio.sleep(0.01)
        assert scheduler._week_done["members"] == date(2026, 11, 23)
        assert await scheduler.tick(now=_on(2026, 11, 24, 16, 0)) == []

        mode["partial"] = True
        started = await scheduler.tick(now=_on(2026, 11, 30, 16, 0))
        await asyncio.sleep(0.01)
        assert scheduler._week_done["members"] == date(2026, 11, 23), (
            "members partial=True 不能被辅助键的形状洗成成功"
        )
        return started

    assert asyncio.run(scenario()) == ["members"]


def test_weekly_history_two_key_missing_does_not_restore_week_done():
    """重启恢复同样按 job 取键：历史里的两键结果 members 失败 → 本周继续补跑。"""
    two_key = {
        "members": {"fact": None, "gap": "all down"},
        "sector-local-history": {"fact": {"gaps": []}, "gap": None},
    }
    scheduler = DataScheduler(
        settings,
        _Market(),  # type: ignore[arg-type]
        history=_weekly_history({"members": [two_key]}),  # type: ignore[arg-type]
        weekly_retry_seconds=0,
    )
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {"members": {"fact": {"partial": False}, "gap": None}}

    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    assert asyncio.run(scheduler.tick(now=_on(2026, 11, 24, 16, 0))) == ["members"]
    assert calls == ["ran"]


def test_ensure_history_two_key_members_failure_is_not_done_directly():
    """直接测 `_ensure_history`：两键结果里 members 失败不能恢复成「今天已跑完」。"""
    two_key = {
        "members": {"fact": None, "gap": "all down"},
        "sector-local-history": {"fact": {"gaps": []}, "gap": None},
    }
    history = _History({"members": two_key})
    scheduler = DataScheduler(settings, _Market(), history=history)  # type: ignore[arg-type]
    day = date(2026, 11, 23)
    scheduler._jobs = [Job("members", time(16, 0), _noop, weekly=True)]

    assert asyncio.run(scheduler._ensure_history(day)) is True

    assert "members" not in scheduler._done
    assert scheduler._week_done == {}
    assert scheduler._history_ready is True


def test_ensure_history_two_key_aux_failure_still_restores_done_directly():
    """直接测 `_ensure_history`：members 成功、辅助键失败 → 恢复完成（辅助键不阻塞）。"""
    two_key = {
        "members": {"fact": {"partial": False, "rows": 10}, "gap": None},
        "sector-local-history": {"fact": None, "gap": "kline 全日失败"},
    }
    history = _History({"members": two_key})
    scheduler = DataScheduler(settings, _Market(), history=history)  # type: ignore[arg-type]
    day = date(2026, 11, 23)
    scheduler._jobs = [Job("members", time(16, 0), _noop, weekly=True)]

    assert asyncio.run(scheduler._ensure_history(day)) is True

    assert scheduler._done["members"] == day
    assert scheduler._week_done["members"] == day - timedelta(days=day.weekday())


def test_ensure_week_history_merges_in_memory_attempts():
    """覆盖 `_weekly_failures` 时不能丢掉覆盖期间追加的尝试（DB 里可能还是 RUNNING）。"""
    auto = _on(2026, 11, 23, 16, 0)
    manual = _on(2026, 11, 23, 16, 5)

    class _History:
        async def successful_result_variants(self, *, since, task_names):
            return {}

        async def attempt_times_since(self, *, since, task_names):
            return {name: [auto] for name in task_names}

    scheduler = DataScheduler(settings, _Market(), history=_History())  # type: ignore[arg-type]
    scheduler._jobs = [Job("members", time(16, 0), _noop, weekly=True)]
    scheduler._weekly_failures = {"members": [manual]}

    async def scenario() -> list[datetime]:
        assert await scheduler._ensure_week_history(date(2026, 11, 23)) is True
        return scheduler._weekly_failures["members"]

    assert asyncio.run(scenario()) == [auto, manual]


def test_ensure_week_history_drops_previous_day_and_dedupes_memory():
    """只并「今天」的内存尝试并按时间戳去重：跨天累积会把周一的失败算进周二。

    DB 里同一时刻的多条尝试是真实尝试，保留条数；内存里与 DB 重复的时刻只算一次。
    """
    yesterday = _on(2026, 11, 22, 16, 0)
    auto = _on(2026, 11, 23, 16, 0)
    manual = _on(2026, 11, 23, 16, 5)

    class _History:
        async def successful_result_variants(self, *, since, task_names):
            return {}

        async def attempt_times_since(self, *, since, task_names):
            return {name: [auto, auto] for name in task_names}

    scheduler = DataScheduler(settings, _Market(), history=_History())  # type: ignore[arg-type]
    scheduler._jobs = [Job("members", time(16, 0), _noop, weekly=True)]
    scheduler._weekly_failures = {"members": [yesterday, auto, manual, manual]}

    async def scenario() -> list[datetime]:
        assert await scheduler._ensure_week_history(date(2026, 11, 23)) is True
        return scheduler._weekly_failures["members"]

    # 昨天丢弃；auto 与 DB 重复（DB 两条保留两条），manual 去重后一条。
    assert asyncio.run(scenario()) == [auto, auto, manual]
    assert scheduler._weekly_attempts_today("members", auto) == 3


def test_weekly_failures_persist_across_restart_within_day():
    """失败次数落在 task_run 里：进程重启不清零，当天 4 次后不再自动重试。"""
    failed = {
        "members": {
            "fact": {"partial": True},
            "gap": None,
            "as_of": "2026-11-23T16:00:00+08:00",
        }
    }
    scheduler = DataScheduler(
        settings,
        _Market(),  # type: ignore[arg-type]
        history=_weekly_history({"members": [failed] * 4}),
    )
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {}

    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    assert asyncio.run(scheduler.tick(now=_on(2026, 11, 23, 20, 0))) == []
    assert calls == []


def test_weekly_retry_uses_backoff_and_daily_cap():
    """周内重试不是每 30 分钟全量：退避 30m→1h→2h→4h，每天最多 4 次。"""
    attempts = 0

    async def _run() -> dict:
        nonlocal attempts
        attempts += 1
        return {"members": {"fact": {"partial": True}, "gap": None}}

    scheduler = DataScheduler(settings, _Market())  # type: ignore[arg-type]
    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    async def scenario() -> list[datetime]:
        started: list[datetime] = []
        for hour in range(16, 24):
            for minute in (0, 20, 40):
                now = _on(2026, 11, 23, hour, minute)
                if await scheduler.tick(now=now):
                    started.append(now)
                await asyncio.sleep(0.01)
        return started

    started = asyncio.run(scenario())

    # 23 日 16:00–23:40 每 20 分钟一个 tick：首跑 + 退避 30m/1h/2h/4h 恰好 4 次后触到每日上限
    assert len(started) == 4
    import itertools

    gaps = [(b - a).total_seconds() for a, b in itertools.pairwise(started)]
    # tick 粒度 20 分钟：30m 冷却要到 16:40 才满足，1h/2h/4h 依次 17:40、19:40、23:40
    assert gaps == [2400, 3600, 7200]


def test_weekly_backoff_resets_across_days():
    """周一失败 4 次后，周二重新从 30m 起退避，而不是把周一的次数算进索引变成 4h。

    复现：周一 16:00/16:20/16:40/17:00 四次 partial；旧实现 `_weekly_retry_wait` 用
    「本周累计次数」取索引，周二第一次重试后立即变成 4h 冷却，16:30/17:30/18:30/19:30
    全被拦。按 30m→1h→2h 退避时，周二的尝试应是 16:00 / 16:30 / 17:30 / 19:30。
    """
    attempts: list[datetime] = []

    async def _run() -> dict:
        return {"members": {"fact": {"partial": True}, "gap": None}}

    scheduler = DataScheduler(settings, _Market())  # type: ignore[arg-type]
    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    async def scenario() -> list[datetime]:
        # 周一：按 30m→1h→2h 的真实退避拿满当日 4 次尝试
        for hour, minute in ((16, 0), (16, 40), (17, 40), (19, 40)):
            now = _on(2026, 11, 23, hour, minute)
            if await scheduler.tick(now=now):
                attempts.append(now)
            await asyncio.sleep(0.01)
        # 周二：每 10 分钟 tick，记录真实启动时刻
        tuesday: list[datetime] = []
        for hour in range(16, 21):
            for minute in range(0, 60, 10):
                now = _on(2026, 11, 24, hour, minute)
                if await scheduler.tick(now=now):
                    tuesday.append(now)
                await asyncio.sleep(0.01)
        return tuesday

    tuesday = asyncio.run(scenario())

    assert len(attempts) == 4
    assert tuesday == [
        _on(2026, 11, 24, 16, 0),
        _on(2026, 11, 24, 16, 30),
        _on(2026, 11, 24, 17, 30),
        _on(2026, 11, 24, 19, 30),
    ]


def test_weekly_attempt_counts_reset_across_days_from_task_run():
    """周一的 4 次失败留在 task_run 里，周二从 0 次开始（首次重试仍按 30m）。"""
    monday_failed = {
        "members": {
            "fact": {"partial": True},
            "gap": None,
            "as_of": "2026-11-23T16:00:00+08:00",
        }
    }
    scheduler = DataScheduler(
        settings,
        _Market(),  # type: ignore[arg-type]
        history=_weekly_history({"members": [monday_failed] * 4}),
        weekly_retry_seconds=0,
    )
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {"members": {"fact": {"partial": False}, "gap": None}}

    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    # 周一 20:00：已满 4 次 → 不再自动重试
    assert asyncio.run(scheduler.tick(now=_on(2026, 11, 23, 20, 0))) == []
    # 周二 16:00：新的一天，尝试次数重置为 0 → 允许首跑
    assert asyncio.run(scheduler.tick(now=_on(2026, 11, 24, 16, 0))) == ["members"]
    assert calls == ["ran"]


def test_weekly_retry_backoff_sequence_is_shared_with_display():
    """退避序列 30m→1h→2h→4h 是 gate 与展示的唯一来源，索引口径锁定。"""
    assert [weekly_retry_backoff(n) for n in (0, 1, 2, 3, 4, 9)] == [
        1800.0,
        1800.0,
        3600.0,
        7200.0,
        14400.0,
        14400.0,
    ]


def test_next_run_matches_scheduler_weekly_gate():
    """展示值 `next_run` 与真实 gate 对拍：到达前不能重试，到达时可以。"""
    scheduler = _scheduler()
    scheduler._jobs = [Job("members", time(16, 0), _noop, weekly=True)]
    first = _on(2026, 11, 23, 16, 0)
    scheduler._weekly_failures = {"members": [first]}

    display = next_run_at(
        KIND_DAILY,
        now=_on(2026, 11, 23, 16, 10),
        at=time(16, 0),
        weekly=True,
        week_done=False,
        weekly_attempts=[first],
    )

    assert display == _on(2026, 11, 23, 16, 30)
    assert scheduler._weekly_can_retry("members", display - timedelta(seconds=1)) is False
    assert scheduler._weekly_can_retry("members", display) is True


def test_next_run_weekly_past_slot_without_attempts_is_immediate():
    """当天 at 已过且今天 0 次尝试：gate 下一 tick 就放行，展示值不能是下一交易日。"""
    now = _on(2026, 11, 23, 16, 10)
    display = next_run_at(
        KIND_DAILY,
        now=now,
        at=time(16, 0),
        weekly=True,
        week_done=False,
        weekly_attempts=[],
        is_trading_day=lambda day: day.weekday() < 5,
    )

    assert display == now
    scheduler = _scheduler()
    scheduler._jobs = [Job("members", time(16, 0), _noop, weekly=True)]
    assert scheduler._weekly_can_retry("members", display) is True


def test_next_run_weekly_non_trading_day_points_to_next_trading_slot() -> None:
    """非交易日 gate 不放行周更任务：next_run 必须是下一个交易日的 at。

    旧实现直接返回「最后一次尝试 + 退避」或 `now`，在周六显示一个永远不会启动的时刻。
    """
    saturday = _on(2026, 11, 28, 16, 10)
    attempt = _on(2026, 11, 28, 16, 0)
    trading = lambda day: day.weekday() < 5

    display = next_run_at(
        KIND_DAILY,
        now=saturday,
        at=time(16, 0),
        weekly=True,
        week_done=False,
        weekly_attempts=[attempt],
        is_trading_day=trading,
    )
    assert display == datetime(2026, 11, 30, 16, 0, tzinfo=CN_TZ)


def test_next_run_weekly_non_trading_day_without_attempts_is_next_slot() -> None:
    """非交易日 0 次尝试也不能返回 `now`（gate 当天不会启动）。"""
    saturday = _on(2026, 11, 28, 16, 10)
    display = next_run_at(
        KIND_DAILY,
        now=saturday,
        at=time(16, 0),
        weekly=True,
        week_done=False,
        weekly_attempts=[],
        is_trading_day=lambda day: day.weekday() < 5,
    )
    assert display == datetime(2026, 11, 30, 16, 0, tzinfo=CN_TZ)


def test_next_run_weekly_on_trading_day_still_uses_backoff() -> None:
    """对照：交易日行为不变（at 已过 + 有尝试 → 退避到点）。"""
    monday = _on(2026, 11, 30, 16, 10)
    attempt = _on(2026, 11, 30, 16, 0)
    display = next_run_at(
        KIND_DAILY,
        now=monday,
        at=time(16, 0),
        weekly=True,
        week_done=False,
        weekly_attempts=[attempt],
        is_trading_day=lambda day: day.weekday() < 5,
    )
    assert display == _on(2026, 11, 30, 16, 30)


def test_next_run_and_gate_agree_after_daily_cap():
    """当天 4 次用尽：展示下一个交易日 16:00，gate 当天剩余时间不再放行、次日恢复。"""
    scheduler = _scheduler()
    scheduler._jobs = [Job("members", time(16, 0), _noop, weekly=True)]
    attempts = [
        _on(2026, 11, 23, hour, minute)
        for hour, minute in ((16, 0), (16, 40), (17, 40), (19, 40))
    ]
    scheduler._weekly_failures = {"members": attempts}

    display = next_run_at(
        KIND_DAILY,
        now=_on(2026, 11, 23, 20, 0),
        at=time(16, 0),
        weekly=True,
        week_done=False,
        weekly_attempts=attempts,
        is_trading_day=lambda day: day.weekday() < 5,
    )

    assert display == _on(2026, 11, 24, 16, 0)
    assert scheduler._weekly_can_retry("members", _on(2026, 11, 23, 23, 59)) is False
    assert scheduler._weekly_can_retry("members", _on(2026, 11, 24, 16, 0)) is True


def test_next_run_after_restart_uses_recovered_attempts():
    """重启后尝试次数从 task_run 恢复，展示与 gate 用同一批 attempts。"""
    failed = {
        "members": {
            "fact": {"partial": True},
            "gap": None,
            "as_of": "2026-11-23T16:00:00+08:00",
        }
    }
    scheduler = DataScheduler(
        settings,
        _Market(),  # type: ignore[arg-type]
        history=_weekly_history({"members": [failed]}),
    )
    scheduler._jobs = [Job("members", time(16, 0), _noop, weekly=True)]

    async def scenario() -> list[datetime]:
        assert await scheduler._ensure_week_history(date(2026, 11, 23)) is True
        return list(scheduler._weekly_failures["members"])

    recovered = asyncio.run(scenario())
    assert recovered == [_on(2026, 11, 23, 16, 0)]
    # 重启后 status 也必须把这批 attempts 暴露给后台（否则页面又回到「明天 at」）
    job = {item["name"]: item for item in scheduler.status()["jobs"]}["members"]
    assert job["weekly_attempts"] == ["2026-11-23T16:00:00+08:00"]

    display = next_run_at(
        KIND_DAILY,
        now=_on(2026, 11, 23, 16, 10),
        at=time(16, 0),
        weekly=True,
        week_done=False,
        weekly_attempts=recovered,
        is_trading_day=lambda day: day.weekday() < 5,
    )
    assert display == _on(2026, 11, 23, 16, 30)


def test_weekly_attempt_count_recovers_error_runs_from_task_run():
    """`error` 运行没有 result，但同样占用当天次数；重启后必须从 task_run 恢复。"""
    class _ErrorHistory:
        async def abandon_running(self, **kwargs) -> int:
            return 0

        async def successful_results_since(self, *, since):
            return {}

        async def successful_result_variants(self, *, since, task_names):
            return {name: [] for name in task_names}  # 本周没有成功

        async def attempt_times_since(self, *, since, task_names):
            # 今天已经试过 4 次（进程重启前全是抛异常）
            return {
                name: [
                    _on(2026, 11, 23, 16, 0),
                    _on(2026, 11, 23, 16, 30),
                    _on(2026, 11, 23, 17, 30),
                    _on(2026, 11, 23, 19, 30),
                ]
                for name in task_names
            }

        async def started(self, *args, **kwargs) -> int:
            return 1

        async def finished(self, *args, **kwargs) -> None:
            return None

    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {"members": {"fact": {"partial": True}, "gap": None}}

    scheduler = DataScheduler(
        settings, _Market(), history=_ErrorHistory()  # type: ignore[arg-type]
    )
    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    assert asyncio.run(scheduler.tick(now=_on(2026, 11, 23, 20, 0))) == []
    assert calls == []


def test_weekly_history_read_failure_pauses_auto_retry():
    """读不出本周历史时不能当成「没跑过」：暂停自动补跑，避免重启风暴。"""
    class _BrokenHistory:
        async def abandon_running(self, **kwargs) -> int:
            return 0

        async def successful_results_since(self, *, since):
            return {}

        async def successful_result_variants(self, *, since, task_names):
            return None

        async def attempt_times_since(self, *, since, task_names):
            raise AssertionError("variants 都读失败时不应继续读尝试次数")

        async def started(self, *args, **kwargs) -> int:
            return 1

        async def finished(self, *args, **kwargs) -> None:
            return None

    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {"members": {"fact": {"partial": False}, "gap": None}}

    scheduler = DataScheduler(
        settings, _Market(), history=_BrokenHistory()  # type: ignore[arg-type]
    )
    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    assert asyncio.run(scheduler.tick(now=_on(2026, 11, 24, 16, 0))) == []
    assert calls == []


def test_weekly_attempt_read_failure_pauses_auto_retry():
    """成功结果读得到、尝试次数读失败：仍不能按「今天没试过」放行。"""
    class _BrokenAttempts:
        async def abandon_running(self, **kwargs) -> int:
            return 0

        async def successful_results_since(self, *, since):
            return {}

        async def successful_result_variants(self, *, since, task_names):
            return {name: [] for name in task_names}

        async def attempt_times_since(self, *, since, task_names):
            return None

        async def started(self, *args, **kwargs) -> int:
            return 1

        async def finished(self, *args, **kwargs) -> None:
            return None

    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {"members": {"fact": {"partial": False}, "gap": None}}

    scheduler = DataScheduler(
        settings, _Market(), history=_BrokenAttempts()  # type: ignore[arg-type]
    )
    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    assert asyncio.run(scheduler.tick(now=_on(2026, 11, 24, 16, 0))) == []
    assert calls == []


def test_weekly_history_any_complete_success_counts_even_after_partial():
    """本周先完整成功、后手动 partial：历史应按「本周内存在 OK」判定，重启后不重跑整周。"""
    scheduler = DataScheduler(
        settings,
        _Market(),  # type: ignore[arg-type]
        history=_weekly_history(
            {
                "members": [
                    {"members": {"fact": {"partial": False, "rows": 10}, "gap": None}},
                    {"members": {"fact": {"partial": True}, "gap": None}},
                ]
            }
        ),
    )
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {}

    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    assert asyncio.run(scheduler.tick(now=_on(2026, 11, 24, 16, 0))) == []
    assert calls == []


def test_weekly_manual_run_racing_history_reload_starts_only_one_run():
    """自动 tick 在 `await` 读历史期间被手动 run_now 抢先：恢复后必须重查 `_running`，只起一个 run。"""
    import threading

    class _SlowPort:
        def __init__(self) -> None:
            self.gate = threading.Event()
            self.start_calls = 0
            self.finish_calls: list[object] = []

        async def abandon_running(self, **kwargs) -> int:
            return 0

        async def started(self, *args, **kwargs) -> int:
            self.start_calls += 1
            return self.start_calls

        async def finished(self, *args, **kwargs) -> None:
            self.finish_calls.append(args)

        async def successful_results_since(self, *, since):
            return {}

        async def successful_result_variants(self, *, since, task_names):
            # 模拟慢查询：等测试在主线程里把手动 run 推进到「在跑」再返回
            await asyncio.get_running_loop().run_in_executor(None, self.gate.wait, 2)
            return {name: [] for name in task_names}

        async def attempt_times_since(self, *, since, task_names):
            return {name: [] for name in task_names}

    port = _SlowPort()
    scheduler = DataScheduler(settings, _Market(), history=port)  # type: ignore[arg-type]
    release = asyncio.Event()

    async def _run() -> dict:
        await release.wait()
        return {}

    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]
    tick_task_box: list[asyncio.Task] = []

    async def scenario() -> None:
        async def _tick() -> list[str]:
            return await scheduler.tick(now=_on(2026, 11, 23, 16, 0))

        tick_task = asyncio.create_task(_tick())
        tick_task_box.append(tick_task)
        await asyncio.sleep(0)  # 让 tick 停在 await 读历史
        await asyncio.sleep(0)  # run_in_executor 真正开跑（否则手动 run 会同步抢先结束）
        assert tick_task.done() is False
        manual = asyncio.create_task(scheduler.run_now("members"))
        await asyncio.sleep(0.01)
        assert scheduler._running == {"members"}
        port.gate.set()
        tick_started = await tick_task
        release.set()
        await manual
        await asyncio.sleep(0.01)
        assert tick_started == [], "手动已在跑，自动分支恢复后不能再起一份"
        assert port.start_calls == 1
        assert len(port.finish_calls) == 1, "只有一个 run，且正常收尾（没有 orphan running 行）"

    asyncio.run(scenario())


# ---------------------------------------------------------------- 周更：手动尝试与自动同一本账
#
# 语义（二选一，本片选「全部计入」）：`run_now`（后台「立即采集」）落的 task_run 行与
# 定时触发完全同构，重启恢复 `attempt_times_since` 会一并计入。所以进程内也必须把
# 手动尝试记进 `_weekly_failures`——否则同一批记录在「运行中 gate」与「重启后 gate」
# 两种算法下得出不同的重试时机。手动触发本身不受每日上限拒绝（人工覆盖），但它会
# 消耗当天的自动重试额度。


def test_manual_failure_consumes_weekly_retry_budget():
    """手动「立即采集」失败也记进当天尝试账本：退避内自动 tick 不能再起一份。"""

    async def _fail() -> dict:
        raise RuntimeError("upstream boom")

    scheduler = DataScheduler(settings, _Market())  # type: ignore[arg-type]
    scheduler._jobs = [Job("members", time(0, 0), _fail, weekly=True)]

    result = asyncio.run(scheduler.run_now("members"))
    assert result["ok"] is False

    attempts = scheduler._weekly_failures["members"]
    assert len(attempts) == 1
    started_at = attempts[0]
    # 距这次手动尝试不足首档退避（30m）：自动 gate 不放行，tick 不会立刻重跑
    assert scheduler._weekly_can_retry("members", started_at) is False
    assert asyncio.run(scheduler.tick(now=started_at)) == []
    # 过了首档退避即可重试（跨天也无妨：当天计数重置后同样放行）
    assert scheduler._weekly_can_retry("members", started_at + timedelta(minutes=30)) is True


def test_manual_attempt_restart_agrees_with_in_process_gate():
    """重启前后对同一批 task_run 判定一致：手动失败那行重启后同样占退避。"""

    async def _fail() -> dict:
        raise RuntimeError("upstream boom")

    scheduler = DataScheduler(settings, _Market())  # type: ignore[arg-type]
    scheduler._jobs = [Job("members", time(0, 0), _fail, weekly=True)]
    asyncio.run(scheduler.run_now("members"))
    started_at = scheduler._weekly_failures["members"][0]
    day = started_at.date()

    class _ManualRunHistory:
        """模拟 task_run：同一条手动失败行在重启后被 `attempt_times_since` 读回。"""

        async def abandon_running(self, **kwargs: object) -> int:
            return 0

        async def successful_results_since(self, *, since):
            return {}

        async def successful_result_variants(self, *, since, task_names):
            return {name: [] for name in task_names}  # 本周尚无成功

        async def attempt_times_since(self, *, since, task_names):
            rows = [started_at] if started_at >= since else []
            return {name: list(rows) for name in task_names}

        async def started(self, *args: object, **kwargs: object) -> int:
            return 1

        async def finished(self, *args: object, **kwargs: object) -> None:
            return None

    restarted = DataScheduler(
        settings, _Market(), history=_ManualRunHistory()  # type: ignore[arg-type]
    )
    restarted._jobs = [Job("members", time(0, 0), _fail, weekly=True)]

    async def restore() -> list[datetime]:
        assert await restarted._ensure_week_history(day) is True
        return list(restarted._weekly_failures["members"])

    assert asyncio.run(restore()) == [started_at]
    for delta in (
        timedelta(0),
        timedelta(minutes=29),
        timedelta(minutes=30),
        timedelta(hours=8),
    ):
        moment = started_at + delta
        assert restarted._weekly_can_retry(
            "members", moment
        ) == scheduler._weekly_can_retry("members", moment), delta


def test_daily_cap_counts_manual_attempts_against_automatic_retry():
    """每日 4 次上限对两条路径用同一本账：手动打满后自动 tick 当天不再跑，重启后也一样。"""
    calls: list[str] = []

    async def _fail() -> dict:
        calls.append("ran")
        raise RuntimeError("upstream boom")

    scheduler = DataScheduler(settings, _Market())  # type: ignore[arg-type]
    scheduler._jobs = [Job("members", time(0, 0), _fail, weekly=True)]

    async def manual_four_times() -> None:
        for _ in range(4):
            await scheduler.run_now("members")

    asyncio.run(manual_four_times())
    attempts = scheduler._weekly_failures["members"]
    assert len(attempts) == 4
    last = max(attempts)
    assert scheduler._weekly_can_retry("members", last) is False
    assert asyncio.run(scheduler.tick(now=last)) == []
    assert calls == ["ran"] * 4

    class _FourAttemptsHistory:
        async def abandon_running(self, **kwargs: object) -> int:
            return 0

        async def successful_results_since(self, *, since):
            return {}

        async def successful_result_variants(self, *, since, task_names):
            return {name: [] for name in task_names}

        async def attempt_times_since(self, *, since, task_names):
            rows = [at for at in attempts if at >= since]
            return {name: list(rows) for name in task_names}

        async def started(self, *args: object, **kwargs: object) -> int:
            return 1

        async def finished(self, *args: object, **kwargs: object) -> None:
            return None

    restarted = DataScheduler(
        settings, _Market(), history=_FourAttemptsHistory()  # type: ignore[arg-type]
    )
    restarted._jobs = [Job("members", time(0, 0), _fail, weekly=True)]
    assert asyncio.run(restarted.tick(now=last)) == []
    assert calls == ["ran"] * 4


def test_manual_success_marks_week_done_and_stops_auto_runs():
    """手动跑成功与自动成功一样写 `_week_done`，本周自动 tick 不再跑。"""
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {"members": {"fact": {"partial": False, "rows": 10}, "gap": None}}

    scheduler = DataScheduler(settings, _Market())  # type: ignore[arg-type]
    scheduler._jobs = [Job("members", time(0, 0), _run, weekly=True)]

    result = asyncio.run(scheduler.run_now("members"))
    assert result["ok"] is True
    day = now_cn().date()
    assert scheduler._week_done["members"] == day - timedelta(days=day.weekday())
    assert asyncio.run(scheduler.tick(now=now_cn())) == []
    assert calls == ["ran"]


# ---------------------------------------------------------------- 周更启动恢复前的状态准确性


def test_weekly_status_reports_not_ready_until_history_restored():
    """恢复完成前不能拿空账本冒充「今天一次没试过」：显式 null，恢复后再报真实值。"""

    class _History:
        async def successful_result_variants(self, *, since, task_names):
            return {name: [] for name in task_names}

        async def attempt_times_since(self, *, since, task_names):
            return {name: [] for name in task_names}

    scheduler = DataScheduler(
        settings, _Market(), history=_History()  # type: ignore[arg-type]
    )
    scheduler._jobs = [Job("members", time(16, 0), _noop, weekly=True)]

    before = scheduler.status()["jobs"][0]
    assert before["weekly_history_ready"] is False
    assert before["weekly_attempts"] is None
    assert before["retry_wait_seconds"] is None
    assert before["week_done"] is False

    assert asyncio.run(scheduler._ensure_week_history(now_cn().date())) is True

    after = scheduler.status()["jobs"][0]
    assert after["weekly_history_ready"] is True
    assert after["weekly_attempts"] == []
    assert after["retry_wait_seconds"] == 1800  # 今天 0 次尝试：首档退避


def test_weekly_status_non_weekly_jobs_keep_old_shape():
    """非周更任务不受影响：`weekly_attempts=[]`、`weekly_history_ready=None`。"""
    scheduler = _scheduler()
    scheduler._jobs = [Job("pools", time(15, 5), _noop)]

    job = scheduler.status()["jobs"][0]

    assert job["weekly_attempts"] == []
    assert job["weekly_history_ready"] is None


# ---------------------------------------------------------------- 周更：手动触发与每日上限


def test_manual_bypass_cap_true_allows_run_after_daily_cap():
    """默认语义（人工覆盖）：当天打满 4 次，手动触发仍可立刻重跑。"""
    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {"members": {"fact": {"partial": False}, "gap": None}}

    scheduler = DataScheduler(settings, _Market())  # type: ignore[arg-type]
    scheduler._jobs = [Job("members", time(0, 0), _run, weekly=True)]
    moment = now_cn()
    scheduler._weekly_failures["members"] = [
        moment - timedelta(minutes=offset) for offset in range(4)
    ]

    result = asyncio.run(scheduler.run_now("members"))

    assert result["ok"] is True
    assert calls == ["ran"]
    assert len(scheduler._weekly_failures["members"]) == 5


def test_manual_bypass_cap_false_rejects_after_daily_cap():
    """`WEEKLY_MANUAL_BYPASS_CAP=false`：当天已达上限时手动触发返回 409，不再空跑。"""
    import pytest

    from app.shared.kernel.errors import Conflict

    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {}

    strict = settings.model_copy(update={"weekly_manual_bypass_cap": False})
    scheduler = DataScheduler(strict, _Market())  # type: ignore[arg-type]
    scheduler._jobs = [Job("members", time(0, 0), _run, weekly=True)]
    moment = now_cn()
    scheduler._weekly_failures["members"] = [
        moment - timedelta(minutes=offset) for offset in range(4)
    ]

    with pytest.raises(Conflict, match="已尝试"):
        asyncio.run(scheduler.run_now("members"))

    assert calls == []
    assert len(scheduler._weekly_failures["members"]) == 4  # 被拒的尝试不记账


def test_manual_bypass_cap_false_rejects_when_attempt_history_unreadable():
    """`WEEKLY_MANUAL_BYPASS_CAP=false` 且尝试次数读失败：409，任务不启动、不记账。"""
    import pytest

    from app.shared.kernel.errors import Conflict

    calls: list[str] = []

    async def _run() -> dict:
        calls.append("ran")
        return {}

    class _History:
        async def successful_result_variants(self, *, since, task_names):
            return {name: [] for name in task_names}

        async def attempt_times_since(self, *, since, task_names):
            return None  # 读不出今天的尝试次数：不能确认是否已达上限

    strict = settings.model_copy(update={"weekly_manual_bypass_cap": False})
    scheduler = DataScheduler(strict, _Market(), history=_History())  # type: ignore[arg-type]
    scheduler._jobs = [Job("members", time(0, 0), _run, weekly=True)]

    with pytest.raises(Conflict) as excinfo:
        asyncio.run(scheduler.run_now("members"))

    assert excinfo.value.detail.get("reason") == "weekly_history_unavailable"
    assert calls == []  # 任务没启动
    # 被拒的尝试不记账：不写尝试次数、不写本周完成标记、不留运行中
    assert not scheduler._weekly_failures.get("members")
    assert "members" not in scheduler._week_done
    assert "members" not in scheduler._running


# ---------------------------------------------------------------- R4/R5：尝试账本的去重/取时一致性


def _merge_case(db_times: list[datetime], memory_times: list[datetime]) -> list[datetime]:
    """直接测 `_merge_attempt_times`：不构造调度器，输入即账本。"""
    from app.system.application.scheduler import _merge_attempt_times

    return _merge_attempt_times(db_times, memory_times)


def test_merge_attempt_times_counts_identical_timestamp_once() -> None:
    """守恒用例（HEAD 也绿）：内存与 DB 指向同一个 started_at 时只算一次尝试。

    R4 已让 `tick` / `run_now` 把同一个 `started_at` 同时写进内存账本与 `task_run`，
    所以生产路径里两边精确相等；这里钉住「同一次尝试不重复计数」这个不变量。
    """
    at = _on(2026, 11, 23, 16, 0)
    assert _merge_case([at], [at]) == [at]


def test_merge_attempt_times_keeps_two_real_attempts_under_one_second_apart() -> None:
    """两次真实尝试相差 500ms 仍是两次：不能再用 ±1s 容忍把它们并成一次。

    这是对「精确匹配/唯一 attempt key」的回归用例——旧实现（±1s 贪心配对）
    会把 16:00:00 与 16:00:00.5 并成 1 次，退避少算一档、每日上限被多放行一轮。
    """
    first = _on(2026, 11, 23, 16, 0)
    second = first + timedelta(milliseconds=500)
    assert _merge_case([first], [second]) == [first, second]


def test_merge_attempt_times_counts_two_real_attempts_two_seconds_apart() -> None:
    """两次真实尝试相差 2s 计 2 次（任务要求的显式边界）。"""
    first = _on(2026, 11, 23, 16, 0)
    second = first + timedelta(seconds=2)
    assert _merge_case([first], [second]) == [first, second]
    assert _merge_case([first, second], [first, second]) == [first, second]


def test_tick_records_same_started_at_in_memory_and_task_run():
    """`tick` 的内存尝试时刻必须与 `_record_start` 落库的 started_at 完全一致。

    两处各自 `now_cn()` 会差几微秒，DB 恢复后与内存账本对不上（同一次尝试计两次）。
    """
    recorded: list[datetime] = []

    class _History:
        async def successful_results_since(self, *, since):
            return {}

        async def successful_result_variants(self, *, since, task_names):
            return {}

        async def attempt_times_since(self, *, since, task_names):
            return {name: [] for name in task_names}

        async def started(self, name, *, trigger, started_at):
            recorded.append(started_at)
            return 1

        async def finished(self, *args, **kwargs):
            return None

    async def _run() -> dict:
        return {"members": {"fact": {"partial": True}, "gap": None}}

    scheduler = DataScheduler(settings, _Market(), history=_History())  # type: ignore[arg-type]
    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    moment = _on(2026, 11, 23, 16, 0)
    assert asyncio.run(scheduler.tick(now=moment)) == ["members"]
    asyncio.run(asyncio.sleep(0))

    assert recorded == [moment]
    assert scheduler._weekly_failures["members"] == [moment]


def test_run_now_records_same_started_at_in_memory_and_task_run():
    recorded: list[datetime] = []

    class _History:
        async def successful_result_variants(self, *, since, task_names):
            return {}

        async def attempt_times_since(self, *, since, task_names):
            return {name: [] for name in task_names}

        async def started(self, name, *, trigger, started_at):
            recorded.append(started_at)
            return 1

        async def finished(self, *args, **kwargs):
            return None

    async def _run() -> dict:
        return {"members": {"fact": {"partial": True}, "gap": None}}

    scheduler = DataScheduler(settings, _Market(), history=_History())  # type: ignore[arg-type]
    scheduler._jobs = [Job("members", time(16, 0), _run, weekly=True)]

    asyncio.run(scheduler.run_now("members"))

    assert len(recorded) == 1
    assert scheduler._weekly_failures["members"] == recorded


def test_next_run_weekly_manual_before_at_waits_for_scheduled_slot():
    """at 之前手动试过一次：退避可能早于 at，但 tick 在 at 前不会放行。

    展示值必须取 `max(退避到点, 今天 at)`，不能显示一个 gate 实际不会启动的时刻。
    """
    now = _on(2026, 11, 23, 8, 0)
    attempt = _on(2026, 11, 23, 7, 50)  # 30m 退避 → 08:20，早于 at 09:00

    display = next_run_at(
        KIND_DAILY,
        now=now,
        at=time(9, 0),
        weekly=True,
        week_done=False,
        weekly_attempts=[attempt],
        is_trading_day=lambda day: day.weekday() < 5,
    )

    assert display == _on(2026, 11, 23, 9, 0)


def test_next_run_weekly_at_passed_still_uses_backoff_after_manual_attempt():
    """at 已过时展示退避到点（与 gate 一致），不会被 at 提前。"""
    now = _on(2026, 11, 23, 16, 10)
    attempt = _on(2026, 11, 23, 16, 0)

    display = next_run_at(
        KIND_DAILY,
        now=now,
        at=time(9, 0),
        weekly=True,
        week_done=False,
        weekly_attempts=[attempt],
        is_trading_day=lambda day: day.weekday() < 5,
    )

    assert display == _on(2026, 11, 23, 16, 30)


def test_t1_roll_job_registered_at_0915() -> None:
    """装配级保护（PR #292 评审 P2-3）：`t1-roll` 必须挂在 09:15、仅交易日。

    09:15–09:30 matcher 不撮合、不能兼任日初作业（item 88 P1-1）；漏注册会让
    隔夜持仓锁到 09:30 之后才可卖，开盘竞价卖单全部被 T+1 拒。09:25 开盘竞价
    结算之前必须解锁完成，所以时点只能是 09:15。
    """
    from app.main import register_t1_roll_job

    class _Trading:
        def repo_scope(self):  # pragma: no cover - 装配测试不执行任务
            raise AssertionError("装配测试不应执行 t1-roll 任务")

    class _MarketData:
        calendar = None

    scheduler = DataScheduler(settings, _Market())  # type: ignore[arg-type]
    register_t1_roll_job(scheduler, _Trading(), _MarketData())
    jobs = {job.name: job for job in scheduler._jobs}

    assert "t1-roll" in jobs, "调度器缺少 t1-roll（T+1 解锁日任务）"
    assert jobs["t1-roll"].at == time(9, 15)
    assert jobs["t1-roll"].trading_day_only is True


def test_daily_retry_budget_backs_off_and_caps_same_day(caplog) -> None:
    """A2 三轮评审 P3-i：启用当日重试预算的日任务，退避放行、上限截断、超限可见。

    逐场隔离的赛事作业把异常吞进回执后声明 `skipped=fetch_failed`，调度器当天续排——
    没有预算时这是「每 20 秒重放一批发往行情源的全量请求」，一个确定性毒场能把当天
    其余场次一起淹在请求洪流里（旧形态异常外溢死在毒场、后面的场根本不取数，反而没有
    这个放大）。预算照 weekly 的 `_weekly_can_retry` 同形：阶梯退避 + 当日次数上限，
    **用完只停当天**，次日预算重置——不是把 N1 修出来的自愈改回「静默不重试」。
    """
    import logging

    attempts: list[int] = []

    async def _flaky() -> dict:
        attempts.append(1)
        return {
            "skipped": "fetch_failed",
            "failed": [{"contest_id": i, "error": "RuntimeError"} for i in range(3)],
        }

    scheduler = _scheduler()
    scheduler._jobs = [
        Job(
            "contest_close",
            time(15, 35),
            _flaky,
            daily_retry_backoff=DAILY_RETRY_BACKOFF_SECONDS,
        )
    ]

    async def _settle() -> None:
        for _ in range(100):
            await asyncio.sleep(0)
            if not scheduler._running:
                return
        raise AssertionError("任务未在预期内结束")

    async def scenario() -> None:
        # 首跑（15:35）→ 2m 档内的 tick 被挡 → 到点放行第二次（15:37）。
        assert await scheduler.tick(now=_at(15, 35)) == ["contest_close"]
        await _settle()
        assert await scheduler.tick(now=_at(15, 36)) == []
        assert await scheduler.tick(now=_at(15, 37)) == ["contest_close"]
        await _settle()
        # 10m 档：15:38 被挡、15:47 放行第 3 次。
        assert await scheduler.tick(now=_at(15, 38)) == []
        assert await scheduler.tick(now=_at(15, 47)) == ["contest_close"]
        await _settle()
        # 30m / 1h / 2h 档依次放行第 4、5、6 次——第 6 次正是当日上限（含首跑）。
        assert await scheduler.tick(now=_at(16, 17)) == ["contest_close"]
        await _settle()
        assert await scheduler.tick(now=_at(17, 17)) == ["contest_close"]
        await _settle()
        assert await scheduler.tick(now=_at(19, 17)) == ["contest_close"]
        await _settle()
        assert len(attempts) == DAILY_RETRY_MAX_ATTEMPTS_PER_DAY
        # 上限用完后当天不再重跑。
        for hm in ((19, 18), (21, 0), (23, 59)):
            assert await scheduler.tick(now=_at(*hm)) == []
        assert len(attempts) == DAILY_RETRY_MAX_ATTEMPTS_PER_DAY
        # 次日预算重置（保留 N1 的自愈语义，不是永久静默）。
        next_day = datetime(2026, 11, 21, 15, 35, tzinfo=CN_TZ)
        assert await scheduler.tick(now=next_day) == ["contest_close"]
        await _settle()

    with caplog.at_level(logging.WARNING, logger="app.system.application.scheduler"):
        asyncio.run(scenario())

    assert len(attempts) == DAILY_RETRY_MAX_ATTEMPTS_PER_DAY + 1
    assert "contest_close" not in scheduler._done, "预算截断不等于当天成功，_done 不能被写"
    capped = [r for r in caplog.records if "重试预算已用完" in r.getMessage()]
    assert len(capped) == 1, "超限必须留一条可见记录，且当天只警告一次"
    assert "仍有 3 场未收口" in capped[0].getMessage()


def test_session_close_reflect_gate_keeps_auto_round_and_never_spins():
    """评审 F-A5：收盘闸门的盘中 skip 既不顶掉当天自动轮，也不自我重排。

    一个场景钉住四条契约（任何一条被未来改动破坏都会红）：
    1) 盘中手动 run_now 返回 `skipped=before_reflect_window`——平铺 fact 顶层键
        必须被 `_needs_another_round` 读到（若这条作业日后被包装成
        `{label: {"fact": …}}`，顶层丢键、判据恒 False、当天误记 done，这里就红）；
    2) 15:10 之前的 tick 一律不启动该 job：`time_of_day < effective_at` 是收敛的
        结构依据——能产出该 skip 的入口只有手动 run_now，定时器从不自我重排；
        若有人日后挪走这道门、或把该 skip 改成收盘前可排的路径，`calls==1` 断言变红；
    3) 15:10 起定时器照常执行并记 done；
    4) done 之后当天不再重跑。
    """
    calls: list[int] = []
    gate_open = {"v": False}

    async def _close_like() -> dict:
        calls.append(1)
        if not gate_open["v"]:
            return {"skipped": SKIP_BEFORE_REFLECT, "reason": "早于收盘口径"}
        return {"trade_date": "2026-11-20", "snapshots": 1}

    scheduler = _scheduler()
    scheduler._jobs = [Job("contest-session-close", time(15, 10), _close_like)]

    async def _settle() -> None:
        for _ in range(100):
            await asyncio.sleep(0)
            if not scheduler._running:
                return
        raise AssertionError("任务未在预期内结束")

    async def scenario() -> None:
        # run_now 返回的是 `_record_end` 的健康条目；作业的平铺 fact 原样进
        # entry["result"]（`_needs_another_round` 与恢复路径 `_fact_of` 读的都是它）。
        entry = await scheduler.run_now("contest-session-close")
        fact = entry["result"]
        assert fact["skipped"] == SKIP_BEFORE_REFLECT
        assert _needs_another_round(fact), (
            "before_reflect_window 必须在 RETRYABLE_SKIPS：被闸门拒绝的一轮不等于跑完"
        )
        assert "contest-session-close" not in scheduler._done, (
            "被拒的一轮若记了当天 done，15:10 自动轮就被顶掉——F-A5 的核心断言"
        )
        assert await scheduler.tick(now=_at(10, 30)) == []
        assert await scheduler.tick(now=_at(14, 59)) == []
        assert len(calls) == 1, "唯一一次执行是手动 run_now；收盘前定时器不得自我重排"
        gate_open["v"] = True
        assert await scheduler.tick(now=_at(15, 10)) == ["contest-session-close"]
        await _settle()
        assert scheduler._done.get("contest-session-close") == _at(15, 10).date()
        assert len(calls) == 2
        assert await scheduler.tick(now=_at(15, 20)) == [], "done 之后当天不再重跑"

    asyncio.run(scenario())


def test_run_now_respects_daily_retry_budget_with_visible_rejection():
    """补单 P2：手动触发走与 tick 相同的当日预算 gate，拒绝 409 且分 reason、不占尝试。

    旧形态 `run_now` 对 `daily_retry_backoff` 作业只 append 记账、从不拒绝——后台
    「数据接口」页连点即可无上限触发全量扫描。修复后：冷却内/超上限都抛 Conflict
    （detail.reason 分 `daily_retry_backoff` / `daily_retry_cap`），且**被拒不记账**
    （与 tick「只在真正启动时记一次尝试」同口径）。
    """
    import pytest as _pytest

    from app.shared.kernel.errors import Conflict as _Conflict

    calls: list[int] = []

    async def _ok() -> dict:
        calls.append(1)
        return {}

    scheduler = _scheduler()
    scheduler._jobs = [
        Job(
            "contest_bust",
            time(15, 35),
            _ok,
            daily_retry_backoff=DAILY_RETRY_BACKOFF_SECONDS,
        )
    ]

    async def scenario() -> None:
        await scheduler.run_now("contest_bust")
        assert len(calls) == 1
        # 紧接着第二次：冷却（首档 2m）内直接 409，任务根本没跑。
        with _pytest.raises(_Conflict) as exc:
            await scheduler.run_now("contest_bust")
        assert exc.value.detail["reason"] == "daily_retry_backoff"
        assert exc.value.detail["attempts_today"] == 1
        assert len(calls) == 1, "被拒的手动触发不得真正执行"
        assert len(scheduler._daily_retries["contest_bust"]) == 1, (
            "被拒不记账：否则连点「立即采集」会把当日预算白白耗尽"
        )
        # 冷却过了 → 放行（把账本里唯一一次尝试拨回 3 分钟前，等价于等了 ≥2m 档）。
        ledger = scheduler._daily_retries["contest_bust"]
        ledger[0] = ledger[0] - timedelta(seconds=180)
        await scheduler.run_now("contest_bust")
        assert len(calls) == 2
        # 当日上限：账本打满后按 reason=daily_retry_cap 拒绝。
        scheduler._daily_retries["contest_bust"] = [
            now_cn() for _ in range(DAILY_RETRY_MAX_ATTEMPTS_PER_DAY)
        ]
        with _pytest.raises(_Conflict) as exc2:
            await scheduler.run_now("contest_bust")
        assert exc2.value.detail["reason"] == "daily_retry_cap"
        assert len(calls) == 2, "超上限同样不得执行"

    asyncio.run(scenario())


def test_run_now_daily_retry_rejection_carries_stable_code_and_retry_after() -> None:
    """六轮 P3：两条当日预算 409 带稳定机器码与结构化等待时长。

    `docs/admin-console.md` 承诺按码分流（调用方判 `data.code`），旧实现只回默认
    `conflict`、建议秒数埋在 message 文本里——文档口径先于能力。修复后：
    - 冷却中 → `system.daily_retry_backoff`，`retry_after_seconds` = 下一档退避；
    - 当日封顶 → `system.daily_retry_cap`，`retry_after_seconds` = 距自然日重置
      （封顶后等完退避档仍会被拒，报档位秒数会误导无谓重试）；
    两条的 detail 秒数与 message 同源（断言其出现在 message 文本里）。
    """
    import pytest as _pytest

    from app.shared.kernel.errors import Conflict as _Conflict

    calls: list[int] = []

    async def _ok() -> dict:
        calls.append(1)
        return {}

    scheduler = _scheduler()
    scheduler._jobs = [
        Job(
            "contest_bust",
            time(15, 35),
            _ok,
            daily_retry_backoff=DAILY_RETRY_BACKOFF_SECONDS,
        )
    ]

    async def scenario() -> None:
        await scheduler.run_now("contest_bust")
        with _pytest.raises(_Conflict) as exc:
            await scheduler.run_now("contest_bust")
        assert exc.value.code == "system.daily_retry_backoff"
        assert exc.value.to_payload()["code"] == "system.daily_retry_backoff"
        detail = exc.value.detail
        assert detail["reason"] == "daily_retry_backoff"
        assert detail["attempts_today"] == 1
        assert detail["retry_after_seconds"] > 0
        assert str(detail["retry_after_seconds"]) in exc.value.message, (
            "detail 秒数必须与 message 同源，不允许两处各算一遍"
        )

        scheduler._daily_retries["contest_bust"] = [
            now_cn() for _ in range(DAILY_RETRY_MAX_ATTEMPTS_PER_DAY)
        ]
        with _pytest.raises(_Conflict) as exc2:
            await scheduler.run_now("contest_bust")
        assert exc2.value.code == "system.daily_retry_cap"
        assert exc2.value.to_payload()["code"] == "system.daily_retry_cap"
        detail2 = exc2.value.detail
        assert detail2["reason"] == "daily_retry_cap"
        assert detail2["retry_after_seconds"] > 0
        assert str(detail2["retry_after_seconds"]) in exc2.value.message
        assert len(calls) == 1, "两条被拒路径都不得真正执行任务"

    asyncio.run(scenario())


def test_run_now_running_conflict_carries_stable_code() -> None:
    """七轮 P3：「任务正在运行中」409 带稳定机器码 `system.task_running`。

    同函数里当日预算两条（六轮）与 weekly 两条（本轮）都进 `data.code`，唯独
    「正在运行中」还吃默认 `conflict`——文档已承诺按码分流，调用方判不动这条。
    真并发验证（不是手改 `_running` 造假象）：第一条 `run_now` 卡在等待里的慢任务
    确实占着运行中集合，第二条同刻触发被拒；被拒方不得提前释放第一条的运行位。
    detail 的 `name` 段保持原样（只加 code，不动既有契约）。
    """
    import pytest as _pytest

    from app.shared.kernel.errors import Conflict as _Conflict

    started = asyncio.Event()
    stop = asyncio.Event()

    async def _slow() -> dict:
        started.set()
        await stop.wait()
        return {}

    scheduler = _scheduler()
    scheduler._jobs = [Job("slow", time(0, 0), _slow)]

    async def scenario() -> None:
        first = asyncio.create_task(scheduler.run_now("slow"))
        await asyncio.wait_for(started.wait(), timeout=5)
        assert scheduler._running == {"slow"}, "前置：第一条确实跑着"
        with _pytest.raises(_Conflict) as exc:
            await scheduler.run_now("slow")
        assert exc.value.code == "system.task_running"
        assert exc.value.to_payload()["code"] == "system.task_running"
        assert exc.value.http_status == 409
        assert exc.value.detail == {"name": "slow"}
        stop.set()
        entry = await asyncio.wait_for(first, timeout=5)
        assert entry["ok"] is True
        assert "slow" not in scheduler._running, "被拒的第二条不得把第一条的运行位清掉"

    asyncio.run(scenario())


def test_manual_bypass_cap_false_weekly_rejections_carry_stable_codes() -> None:
    """七轮 P3：weekly 两条手动拒绝（历史不可读 / 当日上限）带稳定机器码。

    四轮 changelog 段（:6908）按 `weekly_daily_cap` 口径写的文档先于代码——当时
    `data.code` 恒为默认 `conflict`，本轮补齐即对齐；`detail.reason` 旧段位保留
    （同 `system.daily_retry_*` 的处理），`task_running` 无 retry_after_seconds、
    weekly 两条的「等到何时」走自然日重置，见 `docs/admin-console.md`。
    """
    import pytest as _pytest

    from app.shared.kernel.errors import Conflict as _Conflict

    async def _run() -> dict:
        raise AssertionError("被拒的手动触发不得真正执行")

    strict = settings.model_copy(update={"weekly_manual_bypass_cap": False})

    class _UnreadableHistory:
        async def successful_result_variants(self, *, since, task_names):
            return {name: [] for name in task_names}

        async def attempt_times_since(self, *, since, task_names):
            return None  # 读不出今天尝试过几次：不能确认是否已达上限

    scheduler = DataScheduler(strict, _Market(), history=_UnreadableHistory())  # type: ignore[arg-type]
    scheduler._jobs = [Job("members", time(0, 0), _run, weekly=True)]
    with _pytest.raises(_Conflict) as exc_unreadable:
        asyncio.run(scheduler.run_now("members"))
    assert exc_unreadable.value.to_payload()["code"] == "system.weekly_history_unavailable"
    assert exc_unreadable.value.detail["reason"] == "weekly_history_unavailable"

    capped = DataScheduler(strict, _Market())  # type: ignore[arg-type]
    capped._jobs = [Job("members", time(0, 0), _run, weekly=True)]
    moment = now_cn()
    capped._weekly_failures["members"] = [
        moment - timedelta(minutes=offset) for offset in range(4)
    ]
    with _pytest.raises(_Conflict) as exc_capped:
        asyncio.run(capped.run_now("members"))
    assert exc_capped.value.to_payload()["code"] == "system.weekly_daily_cap"
    assert exc_capped.value.detail["reason"] == "weekly_daily_cap"
