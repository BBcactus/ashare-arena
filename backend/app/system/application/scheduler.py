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
import math
import time as time_module
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from app.core.config import Settings
from app.marketdata.domain import index_catalog
from app.marketdata.infrastructure.container import MarketDataContainer
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict, NotFound
from app.shared.kernel.time import CN_TZ, combine_cn, now_cn, now_utc
from app.system.domain.task import (
    DAILY_RETRY_MAX_ATTEMPTS_PER_DAY,
    TRIGGER_MANUAL,
    TRIGGER_SCHEDULE,
    WEEKLY_MAX_ATTEMPTS_PER_DAY,
    TaskRunWriterPort,
    daily_retry_backoff,
    weekly_retry_backoff,
)

logger = logging.getLogger(__name__)

DEFAULT_INDEXES = index_catalog.default_index_keys()
ERROR_TEXT_LIMIT = 500

#: 任务自己声明「本轮没干完、下一 tick 接着来」的跳过原因。
#: 只有**瞬时**原因才续跑：上游还没出数（`empty`）、请求失败（`fetch_failed`）、
#: 本轮抓到的全是脏行（`invalid_rows`，竞价窗口内下一轮可能就正常了）。
#: 窗口外（`outside_auction_window`）与节假日（`non_trading_day`）是确定性的，
#: 重试只会空转，不算没干完。
#: `before_reflect_window`（评审 F-A5）：收盘唤醒被时点闸门挡下——早于收盘口径的
#: 执行**没做过任何写**，当天 15:10 后的自动轮仍是「待跑」；若把它记成干完，
#: 盘中一次手动 run_now 就把当天唯一的自动轮顶掉，名次快照永远缺一天。
RETRYABLE_SKIPS = frozenset(
    {"empty", "fetch_failed", "invalid_rows", "before_reflect_window"}
)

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
    # 板块资金流历史回补与日线回补同走 budget 枚举形：本轮有落库进展但仍有缺口
    # （stopped="budget" 且 inserted>0）→ 续跑，下一 tick 只补未落库板块（已到
    # 目标日的会被 skipped）；零写轮走 RETRYABLE_SKIPS（fetch_failed），同样受
    # 作业时窗收敛。develop 侧的 bool 形（stopped=True + rows>0）分支已随协议
    # 合一移除——枚举形下不再产生 True，见 SyncSectorFlowHistory.execute。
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


#: `_payload_of` 的哨兵：多键结果里没有匹配 job 名的 payload，调用方必须保守判定。
_MULTI_PAYLOAD = object()

#: job 名与 `run_sync` 结果键不一致时的别名（按 job 取 payload 不能落空）。
_RESULT_KEY_ALIASES = {
    # 15:06 的强势股池任务名带 `-pool`，`run_sync(["sprint"])` 的结果键是 `sprint`。
    "sprint-pool": "sprint",
}


def _result_key(name: str) -> str:
    """job 名 → 结果键：`seal:10:00` 这类先去掉槽位后缀，再查别名表。"""
    base = name.split(":", 1)[0]
    return _RESULT_KEY_ALIASES.get(base, base)


def _payload_of(result: Any, name: str | None) -> Any:
    """从 `run_sync` 的结果里取出 `name`（job 名）对应的 payload。

    `run_sync(["members"])` 会额外返回辅助键 `sector-local-history`，所以不能再用
    「结果必须恰好一个键」来判定成员任务是否完成——那会把 members 的
    `fact=None + gap` 洗成「非单键」而误判成功。

    - `name` 命中（含 `sprint-pool`→`sprint`、`seal:10:00`→`seal` 别名）→ 用该键；
    - 未命中且只有一个键 → 用它（单键包装 / 历史行）；
    - 多个键且无一个命中 → 返回 `_MULTI_PAYLOAD`，由调用方按「任一失败即未完成」保守判定；
    - 不是可识别的包装（直接是 fact，或 ToolResult 四段）→ `None`。

    **辅助键失败有意不阻塞周更**：命中 job 名时只看该 payload；`sector-local-history`
    失败只影响它自己，不能把 `members` 的完整成功拖成未完成。
    """
    if not isinstance(result, dict):
        return None
    if name:
        if name in result:
            return result[name]
        alias = _result_key(name)
        if alias in result:
            return result[alias]
    if len(result) == 1:
        return next(iter(result.values()))
    if result and all(isinstance(v, dict) and "fact" in v for v in result.values()):
        return _MULTI_PAYLOAD
    return None


def _fact_of(result: Any, name: str | None = None) -> Any:
    """从 task_run.result 里取任务事实。

    多数采集任务的结果是 `{"<label>": {"fact": {...}, "gap": ..., "as_of": ...}}`
    （`run_sync` 的包装），`kline-daily` / `auction-snapshot` 等则直接是 fact。
    传入 `name` 时优先取同名 payload；多键且无匹配时原样返回（交给周更判定保守处理）。
    """
    payload = _payload_of(result, name)
    if payload is _MULTI_PAYLOAD:
        return result
    # 只解包 `{fact, gap, ...}` 包装；单键直接 fact（如 `{"skipped": "empty"}`）
    # 必须原样返回，否则会把裸 fact 的单个值当成整条事实、判错「跑没跑完」。
    if isinstance(payload, dict) and "fact" in payload:
        return payload["fact"]
    return result


def _completed_in_history(result: Any, name: str | None = None) -> bool:
    """task_run 里那条 ok 是否真的把当天这一轮跑完了。

    `ok` 只代表「没有抛异常」，预算用尽后还有 pending、或瞬时 `empty`/`fetch_failed`
    的轮次会继续在下一 tick 重跑。启动恢复 `_done` 时必须沿用同一判定，否则会把
    「没跑完但没报错」误当成已完成，当天再也不补。
    """
    return not _needs_another_round(_fact_of(result, name))


def _week_start(day: date) -> date:
    """`day` 所在 ISO 周的周一。"""
    return day - timedelta(days=day.weekday())


def _merge_attempt_times(
    db_times: Sequence[datetime], memory_times: Sequence[datetime]
) -> list[datetime]:
    """把 DB 恢复的尝试时刻与内存账本合并，按**精确 started_at** 识别「同一次尝试」。

    唯一 attempt key 就是 `started_at`：`tick` / `run_now` 已把同一个时刻同时写进
    内存账本与 `task_run`（见 `_record_start(started_at=...)`），生产路径里两边相等。
    因此这里用精确等值配对，不再按 ±1s 容忍——两次真实尝试即使只隔 500ms 也是两次，
    容忍会把它们并成一次、让退避少算一档、每日上限被多放行。

    DB 里同一时刻的多条**真实尝试**保留条数（多重集合逐条消费）；内存里完全相同的
    重复项仍只算一次（同一次尝试被重复 append）。
    """
    merged = sorted(db_times)
    available: dict[datetime, int] = {}
    for at in merged:
        available[at] = available.get(at, 0) + 1
    extra: list[datetime] = []
    seen_memory: set[datetime] = set()
    for at in sorted(memory_times):
        if at in seen_memory:
            continue
        seen_memory.add(at)
        if available.get(at, 0) > 0:
            available[at] -= 1  # 本次尝试已由 DB 行代表
            continue
        extra.append(at)
    return sorted([*merged, *extra])


def _payload_partial(payload: Any) -> bool:
    """单个 payload（`{fact, gap, ...}` 或裸 fact）是否声明了「这一轮没完成」。"""
    if not isinstance(payload, dict):
        return False
    fact = payload.get("fact") if "fact" in payload else payload
    if not isinstance(fact, dict):
        return False
    if "partial" in fact:
        return bool(fact["partial"])
    gaps = fact.get("gaps")
    if isinstance(gaps, list) and gaps:
        return True
    count = fact.get("gap_count")
    return isinstance(count, int) and count > 0


def _weekly_partial(result: Any, name: str | None = None) -> bool:
    """周更任务这一轮是否**没完成**：部分失败 / 覆盖不足 / 整体失败都不写完成标记。

    优先看任务自己声明的 `partial`（`SyncSectorMembers` / `SyncSecurities` 会写），
    没有该字段时退回 `gaps` / `gap_count`（兼容 run_sync 的包装）。
    wrapper 的形状 `{"<label>": {"fact": None, "gap": "..."}}`（上游全挂返回 `missing`）
    必须视为未完成——`ok` 只代表没抛异常，一次全量故障不能锁死整周。

    `name` 存在时按 job 选键（members 结果还含 `sector-local-history`）；
    多键且无匹配时**任一** payload 未完成即算未完成，不默认成功。
    """
    payload = _payload_of(result, name)
    if payload is _MULTI_PAYLOAD:
        return any(_payload_partial(item) for item in result.values())
    return _payload_partial(payload if payload is not None else result)


def _payload_missing(payload: Any) -> bool:
    """单个 payload 是否为「整体失败」（`fact is None` 且带 gap）。"""
    if not isinstance(payload, dict) or "fact" not in payload:
        return False
    return payload.get("fact") is None and bool(payload.get("gap"))


def _weekly_missing(result: Any, name: str | None = None) -> bool:
    """wrapper 结果里 `fact is None` 且带 gap：任务整体失败（与抛异常同级）。

    同 `_weekly_partial`：按 job 选键；多键且无匹配时任一 payload 整体失败即算失败。
    """
    payload = _payload_of(result, name)
    if payload is _MULTI_PAYLOAD:
        return any(_payload_missing(item) for item in result.values())
    return _payload_missing(payload)


#: 周更任务的退避/每日上限与后台 `next_run` 展示共用 `app.system.domain.task`
#: 里的同一份定义（`WEEKLY_BACKOFF_SECONDS` / `weekly_retry_backoff`）。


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

    `weekly`：低频静态数据（证券主数据 / 板块成分）**每个自然周成功一次**即可。
    本周尚无成功记录时，每个交易日 `at` 之后都可以补跑（失败/进程不在/周中部署都能
    在本周内补上）；成功后本周不再跑。手动触发（`run_now` / CLI）不受此限制。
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
    #: 每周成功一次；本周未成功时按交易日补跑（用于低频静态数据）。
    weekly: bool = False
    #: 日任务当日重试预算（A2 评审 P3-i）：None = 不启用（沿用旧语义，声明「本轮没干完」
    #: 就每 tick 续排）。启用时按该阶梯做相邻尝试的最小间隔，并限制每天总尝试次数
    #: （含首跑，`DAILY_RETRY_MAX_ATTEMPTS_PER_DAY`）——给逐场隔离、把失败吞进回执的
    #: 赛事作业用：毒场不再每 20 秒放大一批发往行情源的全量批次。
    daily_retry_backoff: tuple[float, ...] | None = None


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
        weekly_retry_seconds: float | None = None,
        materialize_indicators: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    ) -> None:
        self._settings = settings
        self._market = market
        #: `indicator` 作业的装配函数：由组合根（`app/main.py`）注入「开 session + 建
        #: analysis 的仓储 + 跑 MaterializeIndicators」这一段。system 的调度器不该
        #: import analysis 的 infrastructure（跨域摸对端仓储，分层门禁的新增违规）；
        #: 时点、开关、task_run 记账仍在这里，只有「取数怎么装」交出去。
        #: 没注入时作业照旧注册（后台任务页仍看得到它），一触发就抛错——
        #: 「任务静默消失」比「任务报错」难查得多。
        self._materialize_indicators = materialize_indicators
        self._interval = interval_seconds
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._orphan_task: asyncio.Task[None] | None = None
        self._orphan_sweep_seconds = orphan_sweep_seconds
        self._done: dict[str, date] = {}
        self._running: set[str] = set()
        self._calendar_day: tuple[date, bool] | None = None
        #: 周更任务本周已成功：task_name -> 本周周一（内存态；启动时从 task_run 恢复）
        self._week_done: dict[str, date] = {}
        self._week_history_start: date | None = None
        #: 周更「今天已尝试几次」的恢复日：跨天必须重读，退避/上限按当天重置
        self._week_history_day: date | None = None
        self._week_history_ready = False
        #: 周更任务**今天**的尝试时间（成功/失败都算；重启后从 task_run 恢复，跨天重置）
        self._weekly_failures: dict[str, list[datetime]] = {}
        #: 启用当日重试预算的日任务，今天的尝试时间（A2 评审 P3-i；进程内账，
        #: 重启当天重新起算——最多多放一个预算的批次，不会回到每 tick 重跑）
        self._daily_retries: dict[str, list[datetime]] = {}
        #: 「预算用完」警告每天一次（否则达到上限后的每个 tick 刷屏）
        self._daily_retry_capped_warned: set[tuple[str, date]] = set()
        #: 测试注入：固定冷却（None = 按 `WEEKLY_BACKOFF_SECONDS` 退避）
        self._weekly_retry_seconds = (
            None if weekly_retry_seconds is None else max(0.0, weekly_retry_seconds)
        )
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

    def add_daily_job(
        self,
        name: str,
        at: time,
        run: Callable[[], Awaitable[object]],
        *,
        trading_day_only: bool = True,
        daily_retry_backoff: Sequence[float] | None = None,
    ) -> None:
        """注册「每交易日 `at` 之后跑一次」的任务（如 09:20 记录当日基准权益）。

        `trading_day_only=False` 时周末也跑：运维巡检这类「表看着没坏、但系统可能卡着」的
        检查在非交易日同样有意义（唤醒积压 / 长事务 / 后台任务报错都没有交易日历概念）。
        """
        self._jobs.append(
            Job(
                name,
                at,
                run,
                trading_day_only=trading_day_only,
                daily_retry_backoff=(
                    tuple(daily_retry_backoff)
                    if daily_retry_backoff is not None
                    else None
                ),
            )
        )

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
            # 周更任务还要恢复「本周是否已成功」，否则重启后会在同周内重跑。
            await self._ensure_week_history(now_cn().date())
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
        """调度状态：任务表 + 今日已跑/在跑。

        **周更任务就绪语义**：`_ensure_week_history` 跑完之前，内存里的尝试账本是空的，
        此时若照常报 `weekly_attempts=[]`，后台会把 `next_run` 算成一个错误的时间
        （像「今天还没试过」）。所以恢复完成前，周更任务显式报
        `weekly_history_ready=false` + `weekly_attempts=null` + `retry_wait_seconds=null`，
        `ListTasks` 据此把 `next_run` 置 null（页面显示「—」而不是假时点）。
        """
        day = now_cn().date()
        week = _week_start(day)
        weekly_ready = self._weekly_status_ready()
        return {
            "enabled": self._settings.scheduler_enabled,
            "force_session": self._settings.scheduler_force_session,
            "interval_seconds": self._interval,
            "jobs": [
                {
                    "name": job.name,
                    "at": self._effective_at(job).strftime("%H:%M"),
                    "weekly": job.weekly,
                    # 展示层据此决定 next_run 是否套 A 股交易日历（外盘 = False）。
                    "trading_day_only": job.trading_day_only,
                    "week_done": (
                        job.weekly and self._week_done.get(job.name) == week
                    ),
                    # 周更状态是否已从 task_run 恢复（完成前 attempts/next_run 不可信）
                    "weekly_history_ready": weekly_ready if job.weekly else None,
                    # 周更任务本周未成功时的退避冷却（秒）；仅作信息展示，
                    # `next_run` 由 `weekly_attempts` 走 domain 的同一套计算。
                    "retry_wait_seconds": (
                        self._weekly_retry_wait(job.name, now_cn())
                        if job.weekly
                        and weekly_ready
                        and self._week_done.get(job.name) != week
                        else None
                    ),
                    # 今天的尝试开始时刻（成功/失败都算，重启后从 task_run 恢复）：
                    # 后台据此把 `next_run` 算成「最后一次尝试 + 第 N 档退避」，
                    # 与调度器 gate（`_weekly_can_retry`）完全一致。恢复完成前给 null，
                    # 不能拿空账本冒充「今天一次都没试过」。
                    "weekly_attempts": (
                        (
                            [at.isoformat() for at in self._weekly_failures.get(job.name, ())]
                            if weekly_ready
                            else None
                        )
                        if job.weekly
                        else []
                    ),
                }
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

    async def _record_start(
        self,
        name: str,
        *,
        trigger: str = TRIGGER_SCHEDULE,
        started_at: datetime | None = None,
    ) -> None:
        # 调用方已经为这次尝试取过时刻（`tick` 的 `moment` / `run_now` 的 `started_at`）时
        # 必须沿用同一个值：内存账本与 `task_run.started_at` 各取一次 `now_cn()` 会差
        # 几十微秒，DB 恢复后同一次尝试会被当成两次。
        started_at = started_at or now_cn()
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
        weekly_jobs = {job.name for job in self._jobs if job.weekly}
        for name, result in results.items():
            if name in window_jobs:
                continue
            # 周更任务「没完成」不算完成：本周内还要补跑，不能恢复成 _done。
            if name in weekly_jobs and (
                _weekly_missing(result, name) or _weekly_partial(result, name)
            ):
                continue
            if _completed_in_history(result, name):
                self._done[name] = day
                if name in weekly_jobs:
                    self._week_done[name] = _week_start(day)
                completed += 1
        self._history_day = day
        self._history_ready = True
        logger.info(
            "补跑去重就绪 %s：%d 个任务当天已成功跑完，其余按已过时点补齐",
            day,
            completed,
        )
        return True

    async def _ensure_week_history(self, day: date) -> bool:
        """从 task_run 恢复「本周哪些周更任务已成功」与「今天已尝试几次」。

        周更任务的判据不是「本周第一个交易日」，而是**本周尚无成功记录**：周一失败、
        进程周一不在、周中首次部署，都能在本周内补跑；成功后本周不再跑。
        判据是「本周内**存在**一次完整成功」，而不是「最近一次成功」——先完整成功、
        后手动 partial 不能被后者遮住。

        **尝试次数按「今天」恢复，跨天重置**：退避与每日上限都只看当天次数。缓存按
        (`week_start`, `day`) 双键失效——只按周缓存会让周一的 4 次尝试在周二继续
        计入索引，把 30m/1h/2h 的退避直接顶成 4h。

        **恢复不分 trigger**：`run_now`（后台「立即采集」）与定时触发落的是同构的
        `task_run` 行，`attempt_times_since` 全部计入。所以手动重试会消耗当天的自动
        重试额度——这条与进程内两个启动分支（`tick` 自动 / `run_now` 手动各记一次
        尝试）是同一口径。

        返回 False = task_run 读不出来，不能确认，暂停自动补跑。
        """
        if self._history is None:
            return True
        start = _week_start(day)
        if (
            self._week_history_ready
            and self._week_history_start == start
            and self._week_history_day == day
        ):
            return True
        weekly_jobs = sorted({job.name for job in self._jobs if job.weekly})
        variants = await self._history.successful_result_variants(
            since=combine_cn(start, time.min), task_names=weekly_jobs
        )
        if variants is None:
            logger.warning(
                "无法从 task_run 恢复本周（%s 起）的周更任务，自动补跑暂停到读取恢复",
                start,
            )
            return False
        # `error` 运行没有 result，但同样占用当天的尝试次数；只读成功结果会让
        # 「进程每天重启一次」绕过每日上限。**手动与自动一视同仁**：`run_now` 落下的
        # 行同样在这里被恢复，否则同一批 task_run 在「进程内 gate」与「重启后 gate」
        # 两种算法下得出不同的退避/上限，重试时机会莫名提前或推迟。
        attempts = await self._history.attempt_times_since(
            since=combine_cn(day, time.min), task_names=weekly_jobs
        )
        if attempts is None:
            logger.warning(
                "无法从 task_run 恢复 %s 的周更尝试次数，自动补跑暂停到读取恢复",
                day,
            )
            return False
        # 合并而不是覆盖：读取期间 `run_now` / 自动 tick 可能已把新尝试写进内存，
        # 而 DB 里那条 task_run 还是 RUNNING（`attempt_times_since` 不一定包含它）。
        # 直接用 DB 结果覆盖会丢掉这些较新的尝试，让退避/上限被重复放行。
        # **只并今天的内存项**：账本按「今天尝试几次」计，跨天累积会把周一的失败算到
        # 周二头上、把退避直接顶满。
        memory_today = {
            name: [at for at in times if at.astimezone(CN_TZ).date() == day]
            for name, times in self._weekly_failures.items()
        }
        merged: dict[str, list[datetime]] = {}
        for name in set(attempts) | {name for name, times in memory_today.items() if times}:
            merged[name] = _merge_attempt_times(
                attempts.get(name, ()), memory_today.get(name, ())
            )
        self._weekly_failures = merged
        for name, results in variants.items():
            if name not in weekly_jobs:
                continue
            if any(
                not (_weekly_missing(result, name) or _weekly_partial(result, name))
                for result in results
            ):
                self._week_done[name] = start
        self._week_history_start = start
        self._week_history_day = day
        self._week_history_ready = True
        return True

    def _weekly_status_ready(self) -> bool:
        """`status()` 能否报出可信的周更尝试账本。

        启动时 `_ensure_week_history` 完成之前为 False（内存账本是空的，不能冒充
        「今天一次都没试过」）；没有执行历史（单测 / 未接库）时视为就绪。
        缓存的按日/按周失效仍由 `_ensure_week_history` 自己管——这里只回答
        「恢复有没有做过」，不改变它每天重读的行为。
        """
        return self._history is None or self._week_history_ready

    def _weekly_attempts_today(self, name: str, moment: datetime | None = None) -> int:
        """今天对该周更任务的尝试次数（手动 + 自动同一本账，跨天重置）。"""
        day = (moment or now_cn()).astimezone(CN_TZ).date()
        return sum(
            1
            for at in self._weekly_failures.get(name, ())
            if at.astimezone(CN_TZ).date() == day
        )

    def _weekly_retry_wait(self, name: str, moment: datetime | None = None) -> float:
        """今天已尝试 N 次后距下一次尝试需要的冷却秒数（`WEEKLY_BACKOFF_SECONDS`）。

        索引只数**今天**的尝试：周二第一次重试重新从 30m 起，不继承周一的 4h。
        """
        if self._weekly_retry_seconds is not None:
            return self._weekly_retry_seconds
        return weekly_retry_backoff(self._weekly_attempts_today(name, moment))

    def _weekly_can_retry(self, name: str, moment: datetime) -> bool:
        """今天尝试次数没到上限，且距最近一次尝试已过退避时间。"""
        day = moment.astimezone(CN_TZ).date()
        todays = [
            at
            for at in self._weekly_failures.get(name, ())
            if at.astimezone(CN_TZ).date() == day
        ]
        if len(todays) >= WEEKLY_MAX_ATTEMPTS_PER_DAY:
            return False
        if not todays:
            return True
        return (moment - max(todays)).total_seconds() >= self._weekly_retry_wait(
            name, moment
        )

    def _daily_retry_on(self, name: str, day: date) -> list[datetime]:
        """该日任务当天（按调度 `day`，不是墙钟）的尝试时刻（预算与退避只数当天）。

        参数是 `day` 而非「now」：tick/测试注入的 `moment` 可以与进程时钟不同——
        用墙钟过滤会把补跑记账全滤掉，退避与上限形同不存在。
        """
        return [
            at
            for at in self._daily_retries.get(name, ())
            if at.astimezone(CN_TZ).date() == day
        ]

    def _daily_retry_can(self, job: Job, moment: datetime) -> bool:
        """当日重试预算 gate（A2 评审 P3-i，照 `_weekly_can_retry` 同形）：
        今天尝试次数没到上限，且距最近一次尝试已过该档退避。"""
        todays = self._daily_retry_on(job.name, moment.astimezone(CN_TZ).date())
        if len(todays) >= DAILY_RETRY_MAX_ATTEMPTS_PER_DAY:
            return False
        if not todays:
            return True
        return (moment - max(todays)).total_seconds() >= daily_retry_backoff(
            len(todays), job.daily_retry_backoff or ()
        )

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
            if job.weekly:
                # 本周尚无成功记录才跑；本轮失败不写成功标记，按 30m→1h→2h→4h 退避、
                # 每天最多 4 次在本周内重试。
                if not await self._ensure_week_history(day):
                    continue
                # `await` 期间 `run_now` 可能抢先启动了同一任务（或读完历史发现本周已成功）：
                # 恢复后**必须重查**，否则自动分支会再起一份，两个 run 并发、`_run_ids` 被覆盖。
                if job.name in self._running:
                    continue
                if self._week_done.get(job.name) == _week_start(day):
                    continue
                if not self._weekly_can_retry(job.name, moment):
                    continue
            if job.daily_retry_backoff is not None and not self._daily_retry_can(
                job, moment
            ):
                # 当日重试预算：退避未到或次数用完，本轮不排（`_run` 里已把「本轮没干完」
                # 记进健康与日志；预算用完时另有当日一次的 warning）。
                continue
            if not self._window_due(job, day, time_of_day):
                continue
            # 收尾轮标记：`_window_due` 已放行且当前时点过 `until`——这是该窗口
            # 当天最后一次自动尝试，跑完即封闭。收尾仍未完成时要按终态记 error
            # （第 3 轮评审 P2：整窗全失败的最后一条 task_run 不能再记 ok=True）。
            window_closing = (
                job.every is not None
                and job.until is not None
                and time_of_day >= job.until
            )
            if job.name in self._running:  # 窗口冷却不 await，这里只是防御
                continue
            if job.weekly:
                # 只在真正启动时记一次尝试：被后面条件拦下不算「今天试过了」。
                # 手动 `run_now` 也记同一本账（见 `run_now`），重启后 `attempt_times_since`
                # 不按 trigger 过滤——三处口径一致，退避与每日上限才不会被绕过。
                self._weekly_failures.setdefault(job.name, []).append(moment)
            if job.daily_retry_backoff is not None:
                # 与 weekly 同口径：启动即记账，手动与自动共用同一本账。
                self._daily_retries.setdefault(job.name, []).append(moment)
            self._running.add(job.name)
            asyncio.create_task(
                self._run(
                    job, day, started_at=moment, window_closing=window_closing
                ),
                name=f"market-job:{job.name}",
            )
            started.append(job.name)
        return started

    def _window_due(self, job: Job, day: date, time_of_day: time) -> bool:
        """窗口轮询的到点判定：冷却过了、且当天窗口还没收尾。

        非窗口任务恒 True。窗口任务（`Job.every` 非空）：
        - 上一次尝试距今不足 `every` 秒 → 跳过；
        - 已到 `until` → 这是收尾尝试，跑完记进 `_window_closed`，当天不再触发。
          收尾轮仍未完成（`_needs_another_round` 为真）时 `task_run` 按终态记
          error（第 3 轮评审 P2：不再「全失败仍记 ok=True」）；库仍没数据时
          数据健康页按 `publish_after=20:00` 转异常。人工补跑不走本判定
          （见 `run_now`，评审 R5：上游当天晚恢复仍可手动拉回）。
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
        self,
        job: Job,
        day: date,
        *,
        trigger: str = TRIGGER_SCHEDULE,
        started_at: datetime | None = None,
        window_closing: bool = False,
    ) -> dict[str, Any]:
        await self._record_start(job.name, trigger=trigger, started_at=started_at)
        try:
            async with self._gate:
                fact = await job.run()
            # `run_sync` 系作业返回 `{label: ToolResult.to_dict()}` 包装，判据只读顶层
            # 键——必须与启动恢复 `_completed_in_history`（:172）同口径先解包再判，
            # 否则包装层里的 `skipped="fetch_failed"` / `stopped="budget"` / `failure`
            # 全部不可见，首轮直接记 `_done`，窗口轮询/续跑名存实亡（C 片第 2 轮 G-0）。
            # `task_run.result` 仍存原包装（`_completed_in_history` 按包装恢复），不动。
            inner = _fact_of(fact, job.name)
            incomplete = _needs_another_round(inner)
            if job.weekly and (
                _weekly_missing(fact, job.name) or _weekly_partial(fact, job.name)
            ):
                incomplete = True
                logger.info(
                    "周更任务本轮未完成，按退避在本周内重试 %s：%s", job.name, fact
                )
            if (
                incomplete
                and job.daily_retry_backoff is not None
                and len(self._daily_retry_on(job.name, day))
                >= DAILY_RETRY_MAX_ATTEMPTS_PER_DAY
                and (job.name, day) not in self._daily_retry_capped_warned
            ):
                # 预算用完必须留可见记录（评审 P3-i）：剩余失败场当天不会再被重试，
                # 调度页/日志里不能装作什么都没发生。每天只警告一次。
                self._daily_retry_capped_warned.add((job.name, day))
                remaining = fact.get("failed") if isinstance(fact, dict) else None
                tail = f"，本轮仍有 {len(remaining)} 场未收口" if isinstance(remaining, list) else ""
                logger.warning(
                    "日任务当日重试预算已用完，当天不再续排：%s（上限 %d 次）%s",
                    job.name,
                    DAILY_RETRY_MAX_ATTEMPTS_PER_DAY,
                    tail,
                )
            if incomplete:
                # 没跑完就不记 done：下一 tick（20s 后）从断点接着补。启用当日重试预算的
                # 任务（A2 P3-i）除外——续排由 `_daily_retry_can` 按阶梯放行，见 tick。
                # 预算型任务（日线回补）靠这条把「一次 15 分钟」变成「一轮接一轮直到补齐」，
                # 否则 `_done` 一天只放行一次，超出预算的票当天永远补不上。
                logger.info("采集本轮未跑完，下一轮继续 %s：%s", job.name, fact)
            else:
                self._done[job.name] = day
                if job.weekly:
                    self._week_done[job.name] = _week_start(day)
            failure = _terminal_failure(inner)
            if failure is None and incomplete and window_closing:
                # 第 3 轮评审 P2：窗口收尾轮（当天最后一次自动尝试）仍未完成——
                # 旧行为每轮全失败都记 ok=True，整窗失败时任务历史/健康页最后一条
                # 是「成功」，运维的自动判据假绿（缺口行在另一张表，不在同页）。
                # 落显式终态：ok=False + 带续跑态原因的 error，可定位；`_done`
                # 照旧不置位，缺口行由采集侧守卫照记，过窗后 tick 不再重排。
                if not isinstance(inner, dict):
                    detail = f"fact={inner!r}"
                else:
                    parts = [
                        f"{key}={inner.get(key)}"
                        for key in ("skipped", "stopped")
                        if inner.get(key)
                    ]
                    detail = " ".join(parts) or "incomplete"
                failure = (
                    f"窗口收尾轮仍未完成（until={job.until:%H:%M}，当天不再自动"
                    f"续跑）：{detail}"
                )
                logger.error("窗口收尾仍不完整 %s：%s", job.name, failure)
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

        **手动不受窗口收敛限制**（第 3 轮评审 R5 实测钉住，用例见
        `tests/test_scheduler.py::test_run_now_bypasses_closed_window_after_hours`）：
        `_window_closed` / 冷却只在 `tick` 的 `_window_due` 一处消费，`run_now` 不查它。
        这正是人工恢复要的语义——上游 18 点才恢复，运维当天仍能手动补跑 sector-flow
        （窗口 17:00 关）/ lhb（窗口 20:00 关）；自动 tick 依旧过窗不重排。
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
                f"任务 {name} 正在运行中，请稍后",
                code="system.task_running",
                detail={"name": name},
            )
        self._running.add(name)
        try:
            if job is not None:
                started_at = now_cn()
                if job.weekly:
                    # 手动尝试与自动尝试共用同一本账：失败同样占用当天的退避与每日上限。
                    # 重启恢复 `attempt_times_since` 不按 trigger 过滤，这里不记就会让
                    # 「运行中 gate」与「重启后 gate」对同一批 task_run 给出不同判定。
                    # 默认 `WEEKLY_MANUAL_BYPASS_CAP=true`：手动触发本身不被每日上限拒绝
                    # （人工覆盖：修好上游后要能立刻重跑）。设为 false 时与自动 gate 对齐，
                    # 当天已达上限直接 409，不再空跑一次耗尽上游。
                    if not self._settings.weekly_manual_bypass_cap:
                        if not await self._ensure_week_history(started_at.date()):
                            raise Conflict(
                                f"无法从执行历史确认 {name} 今天的尝试次数，"
                                "WEEKLY_MANUAL_BYPASS_CAP=false 时拒绝手动触发",
                                code="system.weekly_history_unavailable",
                                detail={"name": name, "reason": "weekly_history_unavailable"},
                            )
                        if (
                            self._weekly_attempts_today(name, started_at)
                            >= WEEKLY_MAX_ATTEMPTS_PER_DAY
                        ):
                            raise Conflict(
                                f"任务 {name} 今天已尝试 {WEEKLY_MAX_ATTEMPTS_PER_DAY} 次"
                                f"（上限 {WEEKLY_MAX_ATTEMPTS_PER_DAY}），"
                                "WEEKLY_MANUAL_BYPASS_CAP=false 时拒绝手动触发",
                                code="system.weekly_daily_cap",
                                detail={"name": name, "reason": "weekly_daily_cap"},
                            )
                    self._weekly_failures.setdefault(name, []).append(started_at)
                if job.daily_retry_backoff is not None:
                    # 补单 P2：手动触发走与 tick 相同的当日预算 gate。评审指到旧形态
                    # 只 `_daily_retries.append` 记账、从不拒绝——后台「数据接口」页反复
                    # 点立即采集就能无上限触发全量扫描（对收盘作业还会绕过时点闸门之外
                    # 的一切节流）。两种候选里选「共用预算」而非「人工 bypass+标注」：
                    # 风险本身就是无限重触发，bypass 只是把无限改成有记录；人工确要
                    # 重跑，最短只等多一档冷却（首档 2m），代价远小于账务风暴。
                    # 被拒时抛 Conflict（409），detail.reason 区分冷却/上限——与 weekly
                    # bypass=false 的返回形态同构；被拒不记尝试（与 tick「只在真正启动时
                    # 记一次尝试」同口径）。
                    if not self._daily_retry_can(job, started_at):
                        todays = self._daily_retry_on(name, started_at.date())
                        capped = len(todays) >= DAILY_RETRY_MAX_ATTEMPTS_PER_DAY
                        if capped:
                            # 封顶按自然日计（`_daily_retry_on` 按 CN 日期过滤）：等完
                            # 末档退避也不会放行，须跨日重置——报档位秒数会误导无谓重试。
                            next_reset = datetime.combine(
                                started_at.date() + timedelta(days=1),
                                time(0, 0),
                                tzinfo=CN_TZ,
                            )
                            retry_after = max(
                                1, math.ceil((next_reset - started_at).total_seconds())
                            )
                        else:
                            # 冷却中：建议等待 = 下一档退避。与 message 同源，只算一遍。
                            retry_after = int(
                                daily_retry_backoff(
                                    len(todays), job.daily_retry_backoff or ()
                                )
                            )
                        raise Conflict(
                            (
                                f"任务 {name} 今天已尝试 {len(todays)} 次"
                                f"（上限 {DAILY_RETRY_MAX_ATTEMPTS_PER_DAY}），"
                                f"约 {retry_after}s 后当日预算按自然日重置，拒绝手动触发"
                            )
                            if capped
                            else (
                                f"任务 {name} 处于当日重试冷却"
                                f"（距上次尝试需 ≥{retry_after}s），请稍后再手动触发"
                            ),
                            code=(
                                "system.daily_retry_cap"
                                if capped
                                else "system.daily_retry_backoff"
                            ),
                            detail={
                                "name": name,
                                "reason": (
                                    "daily_retry_cap" if capped else "daily_retry_backoff"
                                ),
                                "attempts_today": len(todays),
                                "retry_after_seconds": retry_after,
                            },
                        )
                    # 真正开跑才记账（与 tick 同一口径，见其注释）。
                    self._daily_retries.setdefault(name, []).append(started_at)
                return await self._run(
                    job, started_at.date(), trigger=TRIGGER_MANUAL, started_at=started_at
                )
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

        async def _indicator() -> dict:
            """选股指标物化（S8）：15:30 日线就绪后 2 分钟跑当天一天。

            首启（表里还没有当日行）自动回填 60 个交易日；表空/无 bar 时用例返回
            gap，`_needs_another_round` 不把它当成功，运维在任务页能看到。

            取数由组合根注入（见 `__init__` 的 `materialize_indicators`）：本域只负责
            「什么时候跑、跑成没跑成」，不 import `analysis` 的仓储实现。
            """
            if self._materialize_indicators is None:
                raise RuntimeError(
                    "indicator 作业未装配：DataScheduler 需要组合根注入 materialize_indicators"
                )
            payload = await self._materialize_indicators()
            logger.info("选股指标物化 %s", payload.get("fact") or payload.get("gap"))
            return payload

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

        async def _overseas_due() -> dict:
            """外盘日线：只采「自己市场收盘后还没采过」的标的。"""
            return await self._sync(
                "overseas", market, "overseas", only_due=("overseas",)
            )

        async def _margin() -> dict:
            return await self._sync("margin", market, "margin")

        async def _share_capital() -> dict:
            return await self._sync("float-shares", market, "float-shares")

        async def _security_status() -> dict:
            return await self._sync("security-status", market, "security-status")

        jobs = [
            # 盘前 ST 刷新（08:30）：只取风险警示板 1–2 页，把当天新戴帽的票 is_st 翻正。
            # 排在开盘前，盘中/盘前按 `is_st` 排除 ST 才不会漏；全量名称/板块留到 15:06。
            Job("security-status", time(8, 30), _security_status),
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
            # 证券主数据 + 流通股本：S1 起从「每周一次」改成**日更**（15:06，避开 15:05 三池）。
            # 15:05 全量 sweep 本来就每天跑池子，不新增上游请求；`float_shares_as_of` 随之
            # 每天准确，修掉「历史回放用最新股本快照」的一阶偏差。名称/市场/板块/is_st 也在
            # 这一轮刷新，并合并 ST 历史区间（status != active 的行不碰）。
            Job("float-shares", time(15, 6), _share_capital),
            Job("flows", time(15, 20), _flows),
            Job("themes", time(15, 21), _themes),
            Job("sector", time(15, 25), _sector),
            Job("index", time(15, 30), _index),
            # 选股指标物化：日线 15:30 定格后 2 分钟落 fact_indicator_daily，
            # screen 的 P1 字段（ma/vol_mult/box_*/rank_*）只读它，不在查询时扫窗口。
            Job("indicator", time(15, 32), _indicator),
            # 补单#2（C 片第 2 轮）：15:40 起每 5 分钟、17:00 关窗。全失败轮
            # （fact.skipped=fetch_failed）与部分未齐轮（budget+inserted>0）在窗内
            # 续跑补齐，窗口收尾即 `_window_closed` 收敛；完整落库当天记 done 提前
            # 退出。没有时窗时 `skipped` 续跑态会变成全天每 20 秒重排（调度器对
            # 无 every/until 的日任务不记 done 就下 tick 重跑）。
            Job("sector-flow", time(15, 40), _sector_flow, every=300.0, until=time(17, 0)),
            # 板块成分是「当前状态」快照，变化很慢：每个自然周成功一次即可。
            # 本周尚无成功记录时任一交易日 16:00 之后都可补跑，成功后本周不再跑；
            # 避免每天抓 1000+ 个板块；`pool-flow` 其余交易日继续用已有成分聚合。
            Job("members", time(16, 0), _members, weekly=True),
            # 东财龙虎榜盘后陆续发布（19:20 左右才稳定）：17:00 起每 5 分钟轮询到 20:00，
            # 当天一旦落库就停。20:00 仍没有 → 数据健康页亮异常。
            Job("lhb", time(17, 0), _lhb, every=LHB_POLL_SECONDS, until=LHB_WINDOW_END),
            # 席位画像：LHB 轮询 20:00 收尾后聚合 90 天，写 lhb_seat_stats + 别名画像标签
            Job("seat-stats", time(20, 5), _seat_stats),
            # 池内资金流：吃当天已落库的池子(15:05)/个股资金流(15:20)/板块资金流(15:40)/成分(16:00)
            Job("pool-flow", time(16, 15), _pool_flow),
            # 外盘不能统一在 16:20 一把采：恒指 16:00 收、日经 14:00、韩指 14:30、
            # 台指 13:30，而欧美要到北京次日 00:30 / 05:00 才收。时间点凑在一起，
            # 要么亚盘晚采半天（日经 14:00 的收盘 16:20 才入库），要么欧美永远停在
            # 上一交易日（16:20 采不到当天 05:00 才收的美股）。改为各市场收盘后各跑
            # 一次，每次只采 `index_catalog.due_overseas_secids` 判定到期的标的：
            #   overseas:eu   00:40  德DAX/英FTSE（00:30 收）
            #   overseas:us   05:30  道指/纳指/标普/美元指数/离岸人民币/期货（03:30–05:15 收）
            #   overseas:asia 14:40  日经/韩国/台湾（13:30–14:30 收）
            #   overseas:hk   16:40  恒指系/富时A50（16:00–16:30 收）
            #   catchup       09:05  兜重启/失败漏掉的（到期才采，已采过不重复打上游）
            # 都跟各市场自己的日历，不受 A 股交易日历限制（`trading_day_only=False`）。
            Job("overseas:eu", time(0, 40), _overseas_due, trading_day_only=False),
            Job("overseas:us", time(5, 30), _overseas_due, trading_day_only=False),
            Job("overseas:asia", time(14, 40), _overseas_due, trading_day_only=False),
            Job("overseas:hk", time(16, 40), _overseas_due, trading_day_only=False),
            Job("overseas:catchup", time(9, 5), _overseas_due, trading_day_only=False),
            # 两融 T+1 发布：16:25 取到的「最新一行」就是昨天（或上一交易日）那行（并回写窗口内多行）；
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
        only_due: tuple[str, ...] = (),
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
                only_due=only_due,
            )
        except Exception as exc:
            # P3.3：抛到调度器的异常同样要落缺口，否则「全源失败」只剩 task_run 里一行。
            recorder = getattr(market, "gap_recorder", None)
            if recorder is not None:
                from app.marketdata.domain.gap import classify_error, classify_exception

                await recorder.record(
                    trade_date=now_cn().date(),
                    data_point=what,
                    # 结构化异常类型优先：AllSourcesUnavailable 的文案含各源
                    # timeout/5xx，纯文本会被误判成单源失败（warn）。
                    error_type=classify_error(
                        str(exc), error_type=classify_exception(exc)
                    ),
                    detail={"error": str(exc), "served_from": "scheduled_sync"},
                )
            raise
        logger.debug("采集 %s @ %s", label, now_utc())
        return results
