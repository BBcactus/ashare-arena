"""撮合循环（matcher）：每 3 秒扫一次队列，按五档吃单。

**下单 ≠ 成交**：下单只入队 + 冻结；这里才真正改资金/持仓。规矩：

- 每轮先跑 T+1 解锁（09:15 后首次，`oms_roll` 幂等去重）；
- 只撮当日的 `submitted/partial`（隔夜残留直接跳过，等日终作业废单）；每单一个独立事务，先拿账户级咨询锁（拿不到跳单，不阻塞循环）；
- 盘口必须「今天 + 新鲜（年龄≤10s）」，否则本轮跳过（订单不废，下一轮再看）；
- 限价是拦截线：买吃 price≤限价 的卖档，卖吃 price≥限价 的买档；
- 成交写四表同事务：`oms_trade` + `oms_position` + `oms_ledger`×2 + `capital_account`；
- 费用按「委托累计成交额」算（最低佣金 5 元只收一次）；
- `matcher_force_session` 仅用于本地非交易时段演示，默认严格按交易时段。
"""
from __future__ import annotations

import asyncio
import logging
import time as time_module
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict
from datetime import date, datetime, time
from decimal import Decimal

from app.core.config import Settings
from app.marketdata.domain.ports import TradingCalendarPort
from app.shared.audit.records import AuditRecord
from app.shared.kernel.errors import Conflict, DataUnavailable, DomainError
from app.shared.kernel.task_run import (
    MATCHER_TASK_NAME,
    TRIGGER_MANUAL,
    TRIGGER_SCHEDULE,
    TaskRunWriterPort,
)
from app.shared.kernel.time import combine_cn, now_cn, trade_date_of
from app.shared.kernel.trace import ensure_trace_id
from app.shared.kernel.trading_rules import Side
from app.trading.application.events import order_event
from app.trading.application.protection import (
    on_buy_fill,
    on_child_fill,
    on_child_terminal,
    on_parent_terminal,
    reconcile_position,
)
from app.trading.application.trigger_engine import TriggerEngine
from app.trading.domain.fill_probability import estimate_fill_probability
from app.trading.domain.matching import (
    MatchPlan,
    QueueState,
    book_gap,
    fee_delta,
    is_sealed,
    plan_order_fills,
)
from app.trading.domain.models import (
    Account,
    BookView,
    LedgerEntry,
    LedgerType,
    MatchSummary,
    Order,
    OrderStatus,
    Position,
    QuoteView,
    T1Roll,
    Trade,
    money,
)
from app.trading.domain.ports import MarketReadPort, TradingRepository
from app.trading.domain.quote_consistency import auction_quote_book_skew_gap
from app.trading.domain.session import order_window

logger = logging.getLogger(__name__)

RepoScope = Callable[[], AbstractAsyncContextManager[TradingRepository]]

ERROR_TEXT_LIMIT = 500


def _error_text(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text if len(text) <= ERROR_TEXT_LIMIT else f"{text[:ERROR_TEXT_LIMIT]}…"


class _ThrottledWarning:
    """同一类失败的 WARNING 限流：首次完整记录，之后按间隔汇总抑制次数。

    为什么需要：可见性写入失败如果是系统性故障（库不可达），每 3 秒一轮 × 每轮
    每单都会打一条带 traceback 的 warning（~35KB），几分钟就能刷满日志。异常本身
    仍由调用方隔离（只丢可见性），这里只压日志量，并把被抑制的次数带进下一次汇总。
    """

    def __init__(self, interval_seconds: float = 60.0) -> None:
        self._interval = interval_seconds
        self._last_at: dict[str, float] = {}
        self._suppressed: dict[str, int] = {}
        self.suppressed_total = 0

    def warn(
        self, key: str, message: str, *, exc_info: bool = False
    ) -> None:
        now = time_module.monotonic()
        last = self._last_at.get(key)
        if last is None:
            self._last_at[key] = now
            self._suppressed[key] = 0
            logger.warning(message, exc_info=exc_info)
            return
        if now - last >= self._interval:
            suppressed = self._suppressed.get(key, 0)
            self._last_at[key] = now
            self._suppressed[key] = 0
            logger.warning(
                "%s（近 %.0fs 同类日志抑制 %d 条）", message, self._interval, suppressed
            )
            return
        self._suppressed[key] = self._suppressed.get(key, 0) + 1
        self.suppressed_total += 1


def should_record_match_skip(
    order: Order, *, reason: str, now: datetime, min_interval_seconds: float
) -> bool:
    """这条跳过原因现在值不值得落库（roadmap #17 的有界写判据）。

    原因变化立即写；同一原因只有在距上次写入达到阈值时才刷新时间戳。
    真正的并发保护在仓储 UPDATE 的 WHERE 条件里，这里只用来省掉明知不会写
    的数据库往返（matcher 每 3 秒一轮，不节流会对每张在途委托每轮写一次）。
    """
    if order.id is None:
        return False
    if order.last_match_skip != reason:
        return True
    if order.last_match_at is None:
        return True
    return (now - order.last_match_at).total_seconds() >= min_interval_seconds


#: 白名单外 plan gap 的通用兜底码（宁可丢具体原因，也不能静默看不见）。
MATCH_SKIP_OTHER = "match.skip_other"

#: 已知但明确不算「跳过原因」的 gap：不落库、也不触发未知码兜底。
NON_SKIP_GAPS: frozenset[str] = frozenset({"slippage"})

#: 可以落到 `oms_order.last_match_skip` 的「本轮没有撮合」原因码（唯一真源）。
#: 与 `docs/trading-engine.md` §八 的「落库」列一一对应；新增码先加到这里，
#: 再同步文档与测试。`slippage` 故意不收：它是成交质量指标（有成交时也可能
#: 出现），不是跳过原因；部分成交也不是原因码。
MATCH_SKIP_CODES: frozenset[str] = frozenset(
    {
        "quote.missing",
        "quote.no_prev_close",
        "quote.book_skew",
        "book.missing",
        "book.no_trade_date",
        "book.not_today",
        "book.stale",
        "book.no_timestamp",
        "book.empty_asks",
        "book.empty_bids",
        "book.limit_up",
        "book.limit_down",
        "book.limit_up_queued",
        "book.limit_down_queued",
        "book.no_fill_in_limit",
        "book.out_of_band",
        "risk.cash",
        "risk.available",
        "risk.insufficient_position",
        "account.busy",
        "account.not_found",
        "auction.pending",
        # 白名单外的 plan gap 统一落这个码：宁可丢具体原因，也不能静默看不见。
        MATCH_SKIP_OTHER,
    }
)


def first_recordable_match_skip(gaps: tuple[str, ...] | list[str]) -> str | None:
    """本轮 plan gaps 里第一个可落库的跳过原因。

    `slippage` 等已知非跳过指标被忽略；白名单外的未知码优先让位给后面的已知码，
    若整轮没有任何已知码则映射为 `match.skip_other`（调用方负责限流打 warning），
    避免新 gap 码静默丢失可见性。
    """
    unknown = False
    for gap in gaps:
        if gap in NON_SKIP_GAPS:
            continue
        if gap in MATCH_SKIP_CODES:
            return gap
        unknown = True
    return MATCH_SKIP_OTHER if unknown else None


def split_stale_orders(
    orders: list[Order], now: datetime
) -> tuple[list[Order], list[Order]]:
    """把隔夜残留委托（提交日期早于今天）摘出来：`(可撮, 应作废)`。

    A 股委托当日有效。正常情况下日终作业 15:05 已把它们置为 `expired`，
    这里只是兜底：日终作业没跑（进程当时没起）时，撮合绝不能用昨天的单撮今天的盘口。
    """
    today = trade_date_of(now)
    fresh: list[Order] = []
    stale: list[Order] = []
    for order in orders:
        if order.submitted_at is not None and trade_date_of(order.submitted_at) < today:
            stale.append(order)
        else:
            fresh.append(order)
    return fresh, stale


class OrderMatcher:
    """交易时段的撮合循环 + T+1 解锁。"""

    def __init__(
        self,
        repo_scope: RepoScope,
        market: MarketReadPort,
        settings: Settings,
        *,
        calendar: TradingCalendarPort | None = None,
        interval_seconds: float | None = None,
        history: TaskRunWriterPort | None = None,
        task_enabled: bool = True,
        trigger_engine: TriggerEngine | None = None,
    ) -> None:
        self._repo_scope = repo_scope
        self._trigger_engine = trigger_engine
        self._market = market
        self._settings = settings
        self._calendar = calendar
        self._interval = interval_seconds or settings.matcher_interval_seconds
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        # 当日 T+1 解锁已完成的日子：竞价窗口（09:15–09:30）只在解锁未完成时跑
        # `run_once`，避免每 3 秒写一条空的 task_run。
        self._rolled_day: date | None = None
        # 后台「任务管理」页的暂停开关（运行时可变；与 settings.matcher_enabled 是「与」关系）
        self._task_enabled = bool(task_enabled)
        self._running = False
        self._history = history
        self._health: dict[str, object] = {"name": MATCHER_TASK_NAME, "state": "never"}
        self._skip_warn = _ThrottledWarning()

    # ---------------- 任务管理视图（后台 /admin/tasks） ----------------
    def enabled(self) -> bool:
        """运行开关：env 总闸 + 后台暂停开关都为真才撮合。"""
        return bool(self._settings.matcher_enabled) and self._task_enabled

    def set_enabled(self, enabled: bool) -> None:
        """后台暂停/恢复即时生效：只停后续轮次，正在跑的一轮跑完。"""
        self._task_enabled = bool(enabled)

    def status(self) -> dict:
        return {
            "name": MATCHER_TASK_NAME,
            "enabled": self.enabled(),
            "interval_seconds": self._interval,
            "running": self._running,
            "started": self._task is not None,
        }

    def health(self) -> dict:
        payload = dict(self._health)
        if self._trigger_engine is not None:
            payload["triggers"] = self._trigger_engine.health()
        return payload

    async def trigger(self) -> dict:
        """后台「立即执行」：与定时轮走同一条 run_once（同样落 task_run），在跑则 Conflict。"""
        await self.run_once(trigger=TRIGGER_MANUAL)
        latest = self._health
        return {
            "name": MATCHER_TASK_NAME,
            "ok": latest.get("state") == "ok",
            "duration_ms": latest.get("duration_ms"),
            "result": latest.get("result"),
            "error": latest.get("error"),
        }

    # ---------------- 生命周期 ----------------
    async def start(self) -> None:
        if not self._settings.matcher_enabled:
            logger.info("matcher disabled by config")
            return
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="trading-matcher")
        logger.info("matcher started (interval=%.1fs)", self._interval)

    async def stop(self) -> None:
        self._stop.set()
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("matcher 关停时仍有未处理异常")
        self._task = None
        logger.info("matcher stopped")

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                # 暂停 / 非交易时段不跑，也就不写 task_run（否则一天两万条空转记录）
                if self.enabled() and not self._running and await self._should_run(now_cn()):
                    await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("matcher round failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)
            except TimeoutError:
                continue

    # ---------------- 一轮撮合 ----------------
    async def run_once(
        self, *, now: datetime | None = None, trigger: str = TRIGGER_SCHEDULE
    ) -> MatchSummary:
        """跑一轮撮合，并把这一轮写进 `task_run`（running → ok/error）。"""
        if self._running:
            raise Conflict(
                "撮合正在运行中，请稍后",
                code="system.matcher_running",
                detail={"name": MATCHER_TASK_NAME},
            )
        self._running = True
        started_at = now_cn()
        started = time_module.monotonic()
        self._health.update(
            {
                "name": MATCHER_TASK_NAME,
                "state": "running",
                "trigger": trigger,
                "started_at": started_at.isoformat(),
                "finished_at": None,
                "duration_ms": None,
                "result": None,
                "error": None,
            }
        )
        run_id: int | None = None
        try:
            run_id = (
                await self._history.started(
                    MATCHER_TASK_NAME, trigger=trigger, started_at=started_at
                )
                if self._history is not None
                else None
            )
            summary = await self._run_once(now)
        except asyncio.CancelledError:
            # 九轮 P1：`started()` 原先在 try 之外——在置运行位后的任何 await 上
            # 被取消（优雅停机、后台手动执行断连）都到不了 `finally`，`_running`
            # 永久停在 True、`_health` 僵尸在 running，此后每轮都被自己挡成
            # 永久 409 `system.matcher_running`。口径对齐调度器 `_run` 的
            # CancelledError 分支：当场收口、取消继续传播。started() 若已把行
            # 提交、却在收尾 await 被取消而交不出 run_id，recorder 按契约自收
            # 该行（`TaskRunWriterPort.started`，十轮 A10-P2）；收口写自身
            # 失败/再被取消则由调度器启动/周期 `abandon_running` 兜底。
            self._finish_health(
                ok=False, error="CancelledError: 任务被取消（进程重启或关闭）", started=started
            )
            await self._ledger_close_safe(
                run_id, ok=False, error="CancelledError: 任务被取消（进程重启或关闭）"
            )
            raise
        except Exception as exc:
            self._finish_health(ok=False, error=_error_text(exc), started=started)
            await self._ledger_close_safe(run_id, ok=False, error=_error_text(exc))
            raise
        else:
            payload = asdict(summary)
            self._finish_health(ok=True, result=payload, started=started)
            if self._history is not None:
                await self._history.finished(
                    run_id,
                    ok=True,
                    finished_at=now_cn(),
                    duration_ms=self._health.get("duration_ms"),
                    result=payload,
                )
            return summary
        finally:
            self._running = False

    async def _ledger_close_safe(
        self, run_id: int | None, *, ok: bool, error: str | None = None
    ) -> None:
        """台账 best-effort 收口：`finished()` 自身抛错只记 warning，不得顶掉本轮
        真实结局（撮合异常/取消）。recorder 对 None run_id 本就是 no-op，这里直接
        跳过，不空转一次调用。"""
        if self._history is None or run_id is None:
            return
        try:
            await self._history.finished(
                run_id,
                ok=ok,
                finished_at=now_cn(),
                duration_ms=self._health.get("duration_ms"),
                error=error,
            )
        except Exception as ledger_exc:  # noqa: BLE001 - 台账收口尽力而为，失败只丢一行账
            logger.warning(
                "matcher: task_run 收口失败（保留本轮真实结局优先）run_id=%s：%s",
                run_id,
                ledger_exc,
            )

    def _finish_health(
        self,
        *,
        ok: bool,
        started: float,
        result: dict | None = None,
        error: str | None = None,
    ) -> None:
        finished = now_cn().isoformat()
        self._health.update(
            {
                "state": "ok" if ok else "error",
                "finished_at": finished,
                "duration_ms": round((time_module.monotonic() - started) * 1000, 1),
                "result": result,
                "error": error,
            }
        )
        if ok:
            self._health["last_success_at"] = finished

    async def _run_once(self, now: datetime | None = None) -> MatchSummary:
        now = now or now_cn()
        summary = MatchSummary()
        # T+1 解锁是「日初作业」，不和连续竞价的时段闸共用一道门（item 88 P1-1）：
        # 09:15–09:30 不撮合，但解锁必须在 09:25 竞价结算之前完成，否则 09:30
        # 首次 roll 会看到竞价买入而整账户跳过，隔夜持仓全天不可卖。
        # `roll_t1` 自带「09:15 起 / 交易日 / 按日幂等」判断，这里无条件调用。
        await self._roll_t1(now)
        if not await self._in_session(now):
            return summary

        # 触发引擎先跑：保护卖单在下一轮就能被撮合，不会等到下一个 3 秒周期。
        if self._trigger_engine is not None:
            trigger_summary = await self._trigger_engine.run_once(now)
            summary.triggers = trigger_summary.as_dict()
            summary.gaps.extend(f"trigger:{gap}" for gap in trigger_summary.gaps)

        async with self._repo_scope() as repo:
            # R14 兜底：连续竞价开始后，09:25 结算漏跑 / 开盘价 gap 留下的
            # `auction_pending` 必须清掉，否则这些单永远不进五档撮合。
            # 正常路径下这里是 0 行（09:25:10 结算已清），>0 说明结算没跑到，要告警。
            # 测试替身没有该方法时跳过（生产仓储实现了它）。
            clear_pending = getattr(repo, "clear_auction_pending", None)
            cleared = (
                await clear_pending(since=combine_cn(trade_date_of(now), time.min))
                if clear_pending is not None
                else 0
            )
            if cleared:
                logger.warning(
                    "matcher: %d 张竞价单在连续竞价开始后仍 pending，已兜底转连续竞价"
                    "（检查 open-auction-settle 是否执行）",
                    cleared,
                )
            orders = await repo.list_open_orders(limit=self._settings.matcher_batch_size)
        summary.scanned = len(orders)
        if not orders:
            return summary

        # 防御：隔夜残留（昨天及更早提交的未成交单）一律不撮，等日终作业作废。
        # A 股委托当日有效，拿昨天的单去撮今天的盘口就是凭空造了一笔成交。
        orders, stale = split_stale_orders(orders, now)
        for order in stale:
            summary.skip(f"{order.code}:stale_order")

        quotes: dict[str, QuoteView | None] = {}
        books: dict[str, BookView | None] = {}
        for order in orders:
            if order.code not in quotes:
                quotes[order.code] = await self._fetch_quote(order.code)
                books[order.code] = await self._fetch_book(order.code)
            try:
                await self._apply(
                    order=order,
                    quote=quotes[order.code],
                    book=books[order.code],
                    now=now,
                    summary=summary,
                )
            except DomainError as exc:
                summary.skip(f"{order.code}:{exc.code}")
            except Exception as exc:
                # 兜底不能让原因消失：task_run 里只剩下一个 "error" 时，
                # 无从判断是撮合判据、数据还是账务写库炸了（item 207 就是这样
                # 静默了半小时）。把异常类型带进本轮 summary，页面/库里都能查。
                logger.exception("match order %s failed", order.id)
                summary.skip(f"{order.code}:error:{type(exc).__name__}")
        if summary.filled_trades:
            logger.info(
                "matcher: scanned=%d orders=%d trades=%d",
                summary.scanned,
                summary.filled_orders,
                summary.filled_trades,
            )
        return summary

    async def _should_run(self, now: datetime) -> bool:
        """循环要不要跑一轮：连续竞价撮合，或开盘竞价窗口里 T+1 解锁还没做。"""
        if await self._in_session(now):
            return True
        return await self._in_roll_window(now)

    async def _in_roll_window(self, now: datetime) -> bool:
        """09:15–09:30 开盘竞价窗口：不撮合，但要在 09:25 结算前完成 T+1 解锁。

        只在当天解锁还没完成时返回 True——解锁完成后窗口内不再空转。
        调度漏跑时（`t1-roll` 没跑）这里就是兜底：进程 09:16 起来也能在
        竞价结算之前把隔夜持仓放开。
        """
        if not order_window(now).opening_auction:
            return False
        today = trade_date_of(now)
        if self._rolled_day == today:
            return False
        if self._calendar is not None:
            calendar = await self._calendar.get_calendar()
            if not calendar.is_trading_day(today):
                return False
        return True

    async def _in_session(self, now: datetime) -> bool:
        # 时段闸最先判：`matcher_force_session` 只能绕过「交易日历」这层本地演示开关，
        # 不能把撮合带进集合竞价窗口（R9）——09:15–09:30 的成交只能由
        # `SettleOpenAuction` 按开盘价产生，连续竞价五档吃单在那段时间没有价可吃。
        window = order_window(now)
        if window.opening_auction or window.close_cancel_locked:
            return False
        if self._settings.matcher_force_session:
            return True
        if not window.can_match:
            return False
        if self._calendar is not None:
            calendar = await self._calendar.get_calendar()
            if not calendar.is_trading_day(trade_date_of(now)):
                return False
        return True

    async def _fetch_quote(self, code: str) -> QuoteView | None:
        try:
            return await self._market.quote(code)
        except (DataUnavailable, DomainError):
            return None

    async def _fetch_book(self, code: str) -> BookView | None:
        try:
            return await self._market.book(code)
        except (DataUnavailable, DomainError):
            return None

    @property
    def _skip_write_interval(self) -> float:
        return self._settings.matcher_skip_write_interval_seconds

    async def _record_skip(self, order: Order, reason: str, now: datetime) -> None:
        """锁外跳过（行情/盘口闸门）：单独事务落跳过原因，不动状态与账务。

        可见性是旁路：写失败只丢这一轮的可见性更新（限流 warning），**不能**把本轮
        从「数据不可用跳过」变成 `error` 顺延。撮合判定不依赖这两列。
        """
        if reason not in MATCH_SKIP_CODES:
            self._skip_warn.warn(
                "unknown-skip-code",
                f"unknown match skip code {reason!r}; recording {MATCH_SKIP_OTHER}",
            )
            reason = MATCH_SKIP_OTHER
        if not should_record_match_skip(
            order,
            reason=reason,
            now=now,
            min_interval_seconds=self._skip_write_interval,
        ):
            return
        assert order.id is not None  # should_record_match_skip 已挡掉未落库委托
        try:
            async with self._repo_scope() as repo:
                wrote = await repo.record_match_skip(
                    order.id,
                    reason=reason,
                    at=now,
                    min_interval_seconds=self._skip_write_interval,
                )
                if not wrote:
                    # 0 行更新是正常路径：订单已被并发撤单/成交进入终态。
                    return
                await repo.commit()
        except Exception:  # noqa: BLE001 - 可见性旁路，失败只丢可见性
            self._skip_warn.warn(
                "record-match-skip",
                f"record match skip failed order={order.id} reason={reason}",
                exc_info=True,
            )
            return
        order.last_match_skip = reason
        order.last_match_at = now

    async def _record_skip_in_txn(
        self,
        repo: TradingRepository,
        order: Order,
        reason: str,
        now: datetime,
    ) -> bool:
        """已持有事务的跳过：同一条有界 UPDATE 写原因，返回是否真的写了。

        仓储返回 False 表示 WHERE 未命中（订单已被并发撤单/成交进入终态），
        这是正常路径，不更新内存对象、也不当成写入成功。
        """
        if reason not in MATCH_SKIP_CODES:
            self._skip_warn.warn(
                "unknown-skip-code",
                f"unknown match skip code {reason!r}; recording {MATCH_SKIP_OTHER}",
            )
            reason = MATCH_SKIP_OTHER
        if not should_record_match_skip(
            order,
            reason=reason,
            now=now,
            min_interval_seconds=self._skip_write_interval,
        ):
            return False
        assert order.id is not None
        wrote = await repo.record_match_skip(
            order.id,
            reason=reason,
            at=now,
            min_interval_seconds=self._skip_write_interval,
        )
        if not wrote:
            # 0 行更新是正常路径：订单已被并发撤单/成交进入终态，不当作成功。
            return False
        order.last_match_skip = reason
        order.last_match_at = now
        return True

    async def _record_skip_in_txn_best_effort(
        self,
        repo: TradingRepository,
        order: Order,
        reason: str,
        now: datetime,
    ) -> bool:
        """锁内跳过（本单不会撮合）：可见性写失败回滚后照常按原因跳过。"""
        try:
            changed = await self._record_skip_in_txn(repo, order, reason, now)
            if changed:
                await repo.commit()
        except Exception:  # noqa: BLE001 - 可见性旁路，失败只丢可见性
            self._skip_warn.warn(
                "record-match-skip",
                f"record match skip failed order={order.id} reason={reason}",
                exc_info=True,
            )
            await repo.rollback()
            return False
        return changed

    async def _apply(
        self,
        *,
        order: Order,
        quote: QuoteView | None,
        book: BookView | None,
        now: datetime,
        summary: MatchSummary,
    ) -> None:
        if quote is None:
            await self._record_skip(order, "quote.missing", now)
            summary.skip(f"{order.code}:quote.missing")
            return
        if quote.prev_close <= 0:
            await self._record_skip(order, "quote.no_prev_close", now)
            summary.skip(f"{order.code}:quote.no_prev_close")
            return
        if book is None:
            await self._record_skip(order, "book.missing", now)
            summary.skip(f"{order.code}:book.missing")
            return
        gap = book_gap(
            book,
            now=now,
            max_age_seconds=self._settings.matcher_book_max_age_seconds,
        )
        if gap:
            await self._record_skip(order, gap, now)
            summary.skip(f"{order.code}:{gap}")
            return
        # 开盘竞价窗口：quote 与五档来自两次独立请求，时间戳对不上就不撮。
        # 事故（09:26）里价格和盘口分属两只股票，这条闸把它变成「本轮跳过」。
        skew_gap = auction_quote_book_skew_gap(
            quote_as_of=quote.as_of,
            book=book,
            now=now,
            max_skew_seconds=self._settings.auction_quote_book_max_skew_seconds,
        )
        if skew_gap:
            await self._record_skip(order, skew_gap, now)
            summary.skip(f"{order.code}:{skew_gap}")
            return

        async with self._repo_scope() as repo:
            if not await repo.try_lock_account(order.account_id):
                await self._record_skip_in_txn_best_effort(
                    repo, order, "account.busy", now
                )
                summary.skip(f"{order.code}:account.busy")
                return
            fresh = await repo.get_order_for_update(order.id)
            if fresh is None or not fresh.status.is_open or fresh.remaining_qty <= 0:
                return
            if fresh.auction_pending:
                # 竞价挂单只能由 09:25 的 `SettleOpenAuction` 按开盘价成交；
                # `_run_once` 的 09:30 兜底会先清标记，这里看到 pending 说明
                # 订单是在清标记之后提交/加锁竞态，跳过等下一轮（R10/R14）。
                await self._record_skip_in_txn_best_effort(
                    repo, fresh, "auction.pending", now
                )
                summary.skip(f"{order.code}:auction.pending")
                return
            account = await repo.get_account(order.account_id, for_update=True)
            if account is None:
                await self._record_skip_in_txn_best_effort(
                    repo, fresh, "account.not_found", now
                )
                summary.skip(f"{order.code}:account.not_found")
                return
            if account.archived:
                # 归档账户不参与任何撮合（item 88 P1-2/P1-5）：收口/退赛后残留的
                # 委托若继续成交，钱和持仓会写进一个用户已经看不到的账户。
                # 在账户行锁内解冻并转 cancelled，与 liquidation/撤单同一套账务。
                await terminate_archived_order(
                    repo,
                    fresh,
                    account,
                    now=now,
                    summary=summary,
                    protection_enabled=self._settings.protection_enabled,
                )
                await repo.commit()
                return
            # 停用/软删 agent 的在途委托同样不再成交（PR #344 评审 F4）：认证层已经
            # 挡住它的新请求，队列里的旧委托若继续撮合，等于停用只停了「下单」、
            # 没停「成交」。锁内重读 `fresh.agent_id` 后再查，避免拿下单时的旧状态。
            agent_block = (
                await repo.agent_access_block_reason(fresh.agent_id)
                if fresh.agent_id is not None
                else None
            )
            if agent_block is not None:
                await terminate_order_for_reason(
                    repo,
                    fresh,
                    account,
                    now=now,
                    summary=summary,
                    reason=(
                        "agent 已停用，委托作废"
                        if agent_block == "agent.disabled"
                        else "agent 已删除，委托作废"
                    ),
                    skip_code=agent_block,
                    protection_enabled=self._settings.protection_enabled,
                )
                await repo.commit()
                return
            position = await repo.get_position(
                order.account_id, order.code, for_update=True
            )
            if fresh.side is Side.SELL and position is None:
                await self._record_skip_in_txn_best_effort(
                    repo, fresh, "risk.insufficient_position", now
                )
                summary.skip(f"{order.code}:risk.insufficient_position")
                return

            if fresh.side is Side.BUY:
                cash_for_order = money(account.available_cash + fresh.frozen_remaining())
                qty_for_order = fresh.remaining_qty
            else:
                assert position is not None
                cash_for_order = None
                # 卖单：本单可交付 = 本单自己冻住的那部分（`Order` 上没有这个字段，
                # 卖单不冻资金，冻结只记在 `position.frozen_qty` 里；`settle_fills` 每笔成交
                # 同一事务里递减 frozen_qty 与累加 filled_qty，所以本单自己冻的恒等于
                # `remaining_qty`）。取三者最小：不超过本单剩余、不吃别的委托冻的量、
                # 不超过可卖量——冻结丢了的时候宁可少卖也不超卖（item 207）。
                qty_for_order = min(
                    fresh.remaining_qty, position.frozen_qty, position.qty_available
                )

            # 贴板成交概率：只有贴板且挂在板价上才需要特征；缺特征 → None → 确定性队列。
            probability: float | None = None
            if self._settings.match_fill_probability_enabled and is_sealed(
                book,
                side=fresh.side,
                limit_up=quote.limit_up,
                limit_down=quote.limit_down,
            ):
                probability = estimate_fill_probability(
                    await repo.load_fill_features(
                        fresh.code,
                        trade_date=book.trade_date or quote.trade_date,
                        now=now,
                    )
                )

            outcome = plan_order_fills(
                side=fresh.side,
                limit_price=fresh.price,
                remaining_qty=fresh.remaining_qty,
                book=book,
                limit_up=quote.limit_up,
                limit_down=quote.limit_down,
                state=QueueState(
                    queue_ahead=fresh.queue_ahead,
                    ref_volume=fresh.queue_ref_volume,
                    ref_seal=fresh.queue_ref_seal,
                    queued_at=fresh.queued_at,
                ),
                let_ratio=self._settings.match_limit_up_let_ratio,
                volume_now=quote.volume,
                prior_amount=fresh.filled_amount,
                cash_for_order=cash_for_order,
                qty_for_order=qty_for_order,
                queue_enabled=self._settings.match_queue_enabled,
                fill_probability=probability,
                order_key=str(fresh.id),
                now=now,
            )
            plan = outcome.plan
            for gap_code in plan.gaps:
                summary.skip(f"{order.code}:{gap_code}")
            # 本轮数据可用、真的执行了撮合：上一轮的非持久化旧原因必须退场。
            # 本轮仍有可落库的 gap（如价格没到拦截线 / 现金不足 / 贴板队列）就写它
            # （覆盖旧原因）；只有没有任何可落库 gap（纯部分成交 / 仅 `slippage`
            # 这类成交质量指标）才清空。
            # 写回走同一订单行的 `save_order`（结算或状态更新时一并提交），不额外开
            # 事务：成交轮可见性与成交同事务原子提交，失败即整轮回滚，不存在只回滚
            # 可见性的中间态。
            current_skip = first_recordable_match_skip(plan.gaps)
            unknown_gaps = [
                gap
                for gap in plan.gaps
                if gap not in MATCH_SKIP_CODES and gap not in NON_SKIP_GAPS
            ]
            if unknown_gaps:
                self._skip_warn.warn(
                    "unknown-plan-gap",
                    f"unknown match skip gap(s) {unknown_gaps}; "
                    f"recording {MATCH_SKIP_OTHER}",
                )
            visibility_changed = False
            if current_skip is not None:
                if should_record_match_skip(
                    fresh,
                    reason=current_skip,
                    now=now,
                    min_interval_seconds=self._skip_write_interval,
                ):
                    fresh.last_match_skip = current_skip
                    fresh.last_match_at = now
                    visibility_changed = True
            elif fresh.last_match_skip is not None:
                fresh.last_match_skip = None
                fresh.last_match_at = now
                visibility_changed = True
            if outcome.queued:
                summary.queue_progress.append(
                    {
                        "code": fresh.code,
                        "order_id": fresh.id,
                        "queue_ahead": outcome.state.queue_ahead,
                        "progressed": outcome.progressed,
                        "volume_delta": outcome.volume_delta,
                        "seal": outcome.seal_now,
                        "filled_qty": sum(fill.qty for fill in plan.fills),
                        "fill_probability": outcome.fill_probability,
                        "fill_gated": outcome.fill_gated,
                    }
                )
            # 队列状态与成交同事务落库：开板/关闸会清空，贴板每轮更新基准与剩余队列。
            state_changed = (
                fresh.queue_ahead,
                fresh.queue_ref_volume,
                fresh.queue_ref_seal,
                fresh.queued_at,
            ) != (
                outcome.state.queue_ahead,
                outcome.state.ref_volume,
                outcome.state.ref_seal,
                outcome.state.queued_at,
            )
            if state_changed:
                fresh.queue_ahead = outcome.state.queue_ahead
                fresh.queue_ref_volume = outcome.state.ref_volume
                fresh.queue_ref_seal = outcome.state.ref_seal
                fresh.queued_at = outcome.state.queued_at
            if not plan.fills:
                if state_changed or visibility_changed:
                    await repo.save_order(fresh)
                    await repo.commit()
                return

            await self.settle_fills(
                repo=repo,
                order=fresh,
                account=account,
                position=position,
                plan=plan,
                quote=quote,
                now=now,
                summary=summary,
                protection_enabled=self._settings.protection_enabled,
                match_type="continuous",
            )
            await repo.commit()

    @staticmethod
    async def settle_fills(
        *,
        repo: TradingRepository,
        order: Order,
        account: Account,
        position: Position | None,
        plan: MatchPlan,
        quote: QuoteView | None,
        now: datetime,
        summary: MatchSummary,
        protection_enabled: bool,
        match_type: str = "continuous",
    ) -> None:
        """同事务落成交：每档一笔 trade、两条流水、一次持仓变更。

        `quote`（本轮喂给撮合的那条行情）透传下来只为一件事：成交事件里记下
        「按哪条行情成交的」——2026-12-04 串号事故里，成交无法追回行情身份。

        连续竞价（五档吃单）与 09:25 开盘竞价结算共用这一段账务：冻结解冻、
        T+1、费用只收一次、成交/流水/事件同事务——两条路径分开写必然漂移。
        `match_type` 只影响成交落库与事件标注，不改变账务口径。
        """
        is_buy = order.side is Side.BUY
        if is_buy and position is None:
            position = Position(
                account_id=account.id,
                code=order.code,
                last_price=order.price,
            )
        assert position is not None
        allow_trial_fill = getattr(repo, "allow_trial_fill", None)
        if is_buy and callable(allow_trial_fill):
            allowed = await allow_trial_fill(
                order=order, account=account, position=position, now=now
            )
            if not allowed:
                return
        # 策略版本闸门（item 641 S3）：版本非 active/账户总闸启用/守卫缺失时撤单不成交。
        allow_strategy_fill = getattr(repo, "allow_strategy_fill", None)
        if is_buy and callable(allow_strategy_fill):
            allowed = await allow_strategy_fill(
                order=order, account=account, position=position, now=now
            )
            if not allowed:
                return
        attribute_trial_trade = getattr(repo, "attribute_trial_trade", None)
        attribute_strategy_trade = getattr(repo, "attribute_strategy_trade", None)
        trade_ids: list[int] = []

        prior_amount = order.filled_amount
        last_trade: Trade | None = None
        for fill in plan.fills:
            fee = fee_delta(order.side, prior_amount, fill.amount)
            amount = money(fill.amount)

            if is_buy:
                cost = money(amount + fee.total)
                if account.cash < cost:
                    summary.skip(f"{order.code}:risk.cash")
                    break
                account.cash = money(account.cash - cost)
                unfreeze = order.frozen_target(order.filled_qty) - order.frozen_target(
                    order.filled_qty + fill.qty
                )
                account.frozen_cash = money(
                    max(Decimal("0.00"), account.frozen_cash - unfreeze)
                )
                new_qty = position.qty_total + fill.qty
                position.cost_price = (
                    (position.cost_price * position.qty_total + amount + fee.total)
                    / new_qty
                ).quantize(Decimal("0.0001"))
                position.qty_total = new_qty
                position.last_price = fill.price
                delta_qty = fill.qty
            else:
                proceeds = money(amount - fee.total)
                # 已实现盈亏不再用账户全仓均价：按试验预算归属分片各自的成本
                # 在 `attribute_trial_trade` / `trial_budget_trade` 里计算（item 635）；
                # 账务入账仍按 proceeds，口径不变。
                account.cash = money(account.cash + proceeds)
                position.qty_total -= fill.qty
                position.qty_available -= fill.qty
                position.frozen_qty = max(0, position.frozen_qty - fill.qty)
                position.last_price = fill.price
                if position.qty_total <= 0:
                    position.qty_total = 0
                    position.qty_available = 0
                    position.cost_price = Decimal("0.0000")
                delta_qty = -fill.qty

            account.sync_withdrawable()
            order.filled_qty += fill.qty
            order.filled_amount = money(prior_amount + amount)
            prior_amount = order.filled_amount

            last_trade = Trade(
                order_id=order.id or 0,
                account_id=account.id,
                code=order.code,
                side=order.side,
                price=fill.price,
                qty=fill.qty,
                amount=amount,
                fee=fee,
                traded_at=now,
                match_type=match_type,
            )
            stored_trade = await repo.add_trade(last_trade)
            if stored_trade is not None:
                last_trade = stored_trade
            # 归属钩子只追加归属记录（试验分片 / strategy_fill），不改账务；
            # 旧 fake 或未落成 id 的实现可能返回 None——不得用它覆盖已写入的成交
            # （否则下一行访问 `last_trade.id` 会崩，事件也失去最后一笔成交）。
            if callable(attribute_trial_trade):
                attributed = await attribute_trial_trade(
                    order=order, trade=last_trade, now=now
                )
                if attributed is not None:
                    last_trade = attributed
            # 策略归属（item 641 S3）：写 strategy_fill + strategy_position（幂等，不改账务）。
            if callable(attribute_strategy_trade):
                attributed = await attribute_strategy_trade(
                    order=order, trade=last_trade, now=now
                )
                if attributed is not None:
                    last_trade = attributed
            if last_trade.id is not None:
                trade_ids.append(int(last_trade.id))
            await repo.add_ledger(
                LedgerEntry(
                    account_id=account.id,
                    trade_date=trade_date_of(now),
                    type=LedgerType.BUY if is_buy else LedgerType.SELL,
                    delta_cash=money(-amount if is_buy else amount),
                    delta_qty=delta_qty,
                    balance_after=account.cash,
                    ref_id=order.id,
                    note=f"成交 {order.code} {fill.qty}@{fill.price}",
                )
            )
            if fee.total > 0:
                await repo.add_ledger(
                    LedgerEntry(
                        account_id=account.id,
                        trade_date=trade_date_of(now),
                        type=LedgerType.FEE,
                        delta_cash=money(-fee.total),
                        delta_qty=0,
                        balance_after=account.cash,
                        ref_id=order.id,
                        note=(
                            f"费用 佣金{fee.commission} 印花税{fee.stamp_tax}"
                            f" 过户费{fee.transfer_fee}"
                        ),
                    )
                )
            summary.filled_trades += 1

        if order.filled_qty >= order.qty:
            order.enter_terminal(OrderStatus.FILLED, at=now)
        elif order.filled_qty > 0:
            order.status = OrderStatus.PARTIAL

        if order.filled_qty > 0:
            summary.filled_orders += 1

        await repo.save_account(account)
        await repo.save_position(position)
        await repo.save_order(order)

        # ---- 保护联动（§5.7：必须与结算同一事务，只改 oms_order_trigger） ----
        if order.filled_qty > 0 and protection_enabled:
            if is_buy:
                # 买单成交/部分成交 → 保护腿 armed，预留 = min(qty, 已成交量)
                await on_buy_fill(repo, order, position, now=now)
            else:
                child = (
                    await repo.get_trigger_by_child_order(order.id)
                    if order.id is not None
                    else None
                )
                if child is not None:
                    await on_child_fill(repo, child, order, now=now)
                # 无论谁卖的，组预留都不得超过剩余持仓
                await reconcile_position(
                    repo, order.account_id, order.code, position, now=now
                )

        # ---- 试验预算（item 635）：成交结算后同事务重算指标、达限只自动停用该试验 ----
        # 放在保护联动之后：若自动停用撤销当前部分成交买单，保护腿会一并撤销。
        notify_trial = getattr(repo, "notify_trial_settled", None)
        if callable(notify_trial) and (
            order.trial_budget_id is not None or trade_ids
        ):
            await notify_trial(
                order=order, account=account, trade_ids=trade_ids, now=now
            )

        # 成交事实回灌事件中枢（与成交同事务：不会出现「有成交没事件」）
        event = order_event(
            order, as_of=now, trade=last_trade, quote=quote, match_type=match_type
        )
        if event is not None:
            await repo.emit(event)

    # ---------------- T+1 ----------------
    async def _roll_t1(self, now: datetime) -> None:
        async with self._repo_scope() as repo:
            await roll_t1(
                repo,
                self._calendar,
                now=now,
                force_session=self._settings.matcher_force_session,
            )
        # 09:15 之后调用过（无论有没有账户要解锁）就记为「今天跑过」：
        # 竞价窗口的循环不再每 3 秒空转写 task_run。09:30 起的撮合轮次仍会
        # 调 `roll_t1`（按日幂等），新账户/漏跑账户在连续竞价里照样补齐。
        if (now.hour, now.minute) >= (9, 15):
            self._rolled_day = trade_date_of(now)


#: 模块级出口：开盘竞价结算（`auction.SettleOpenAuction`）复用连续竞价的同一套账务。
#: `OrderMatcher.settle_fills` 是 staticmethod，取出来就是普通函数。
settle_fills = OrderMatcher.settle_fills


async def terminate_order_for_reason(
    repo: TradingRepository,
    order: Order,
    account: Account,
    *,
    now: datetime,
    summary: MatchSummary,
    reason: str,
    skip_code: str,
    protection_enabled: bool = False,
) -> None:
    """「不该撮合的残留委托」统一收口：解冻 → `cancelled`，并回灌事件（不撮合）。

    两条内部成交路径共用同一套账务（与 `liquidation._cancel_open_orders` 一致：
    买解冻资金、卖解冻数量）：归档账户（`account.archived`）与停用/软删 agent
    （`agent.disabled` / `agent.deleted`）。调用方已持有账户行锁与咨询锁。

    `protection_enabled=True` 时（与 `cancel_order_locked` 同一口径）在同一账户锁
    事务内收口保护腿：被作废的是买单 → 取消其 `pending_fill` 保护腿（已 `armed`
    的不动，停用/归档 agent 的腿引擎本就不再评估）；被作废的是保护子单 →
    `on_child_terminal` 走既有的回 `armed`/终结流转并 resume OCO 兄弟腿，不留
    「父单已 cancelled、腿永远挂着旧 parent」的孤儿形态。作废属系统行为，统一落
    一条 append-only 审计（`actor_type=system`，`detail` 带作废来源）。
    """
    if order.side is Side.BUY:
        account.frozen_cash = money(
            max(Decimal("0.00"), account.frozen_cash - order.frozen_remaining())
        )
        account.sync_withdrawable()
        await repo.save_account(account)
    else:
        # 锁内重读持仓（列读绕过身份映射）：与卖单废单/竞价结算同法。调用方要么在
        # 每单一个新 `repo_scope` 的连续竞价里（无跨单复用），要么在每单 flush 的
        # 竞价结算批次里；后者若会话里仍强引用旧 `OmsPosition`，按旧值整行回写会
        # 冲掉同批已 flush 的持仓变化（roadmap #20②，PR #322 评审 C1）。
        position = await repo.get_position_for_update(order.account_id, order.code)
        if position is not None:
            position.frozen_qty = max(0, position.frozen_qty - order.remaining_qty)
            await repo.save_position(position)
    order.enter_terminal(OrderStatus.CANCELLED, at=now)
    order.reason = f"{order.reason} | {reason}" if order.reason else reason
    await repo.save_order(order)
    event = order_event(order, as_of=now, reason=reason)
    if event is not None:
        await repo.emit(event)

    # ---- 保护联动（§5.7，与作废同一事务；锁序沿用调用方的 advisory → 行锁） ----
    if protection_enabled:
        if order.side is Side.BUY:
            await on_parent_terminal(repo, order, now=now, reason=skip_code)
        else:
            child = (
                await repo.get_trigger_by_child_order(order.id)
                if order.id is not None
                else None
            )
            if child is not None:
                await on_child_terminal(repo, child, order, now=now)

    await repo.add_audit(
        AuditRecord(
            actor_type="system",
            actor_id="order-auto-cancel",
            action="cancel_order",
            result="success",
            subject_type="order",
            subject_id=str(order.id),
            trace_id=ensure_trace_id(),
            detail={
                "reason": reason,
                "skip_code": skip_code,
                "code": order.code,
                "side": str(order.side),
                "account_id": str(account.id),
                "trigger": "auto_terminate",
            },
        )
    )
    summary.skip(f"{order.code}:{skip_code}")


async def terminate_archived_order(
    repo: TradingRepository,
    order: Order,
    account: Account,
    *,
    now: datetime,
    summary: MatchSummary,
    protection_enabled: bool = False,
) -> None:
    """归档账户的残留委托：解冻 → `cancelled`，并回灌事件（不撮合）。

    连续竞价（matcher `_apply`）与 09:25 开盘竞价结算（`SettleOpenAuction`）
    共用这一段账务：归档账户不该在任何撮合路径产生成交，收口/退赛后残留的
    委托只能解冻作废。
    """
    await terminate_order_for_reason(
        repo,
        order,
        account,
        now=now,
        summary=summary,
        reason="账户已归档，委托作废",
        skip_code="account.archived",
        protection_enabled=protection_enabled,
    )


#: T+1 解锁的计划时点：交易日 09:15（开盘集合竞价开始，09:25 竞价结算之前）。
T1_UNLOCK_TIME = time(9, 15)


async def roll_t1(
    repo: TradingRepository,
    calendar: TradingCalendarPort | None,
    *,
    now: datetime | None = None,
    force_session: bool = False,
) -> list[dict]:
    """T+1 解锁：交易日 09:15 起首次执行，按 (账户, 交易日) 幂等。

    解锁口径是 `qty_available = qty_total − 当日买入数量`（逐票），不是直接把
    `qty_total` 全放成可卖：09:25 开盘竞价结算发生在 09:15 解锁之后，当天竞价
    买入的部分必须继续锁到下一交易日。正常 09:15 解锁时当日还没有任何成交，
    等价于「隔夜持仓全部可卖」；调度漏跑、10:00 才补跑时，也不会把当天已经
    买入的部分错误放成可卖（T+1 不破）。

    `t1.missed` 判据只绑定**解锁时点（09:15）之前**的买入成交：正常交易日 09:15
    前不可能有成交，出现即说明成交时间异常，此时不冒险中途解锁、记 `t1.missed`
    跳过该账户；09:25 竞价结算在解锁时点之后，不会毒化当天解锁。
    """
    now = now or now_cn()
    if not force_session and (now.hour, now.minute) < (9, 15):
        return []
    today = trade_date_of(now)
    if not force_session and calendar is not None:
        cal = await calendar.get_calendar()
        if not cal.is_trading_day(today):
            return []
    unlock_cutoff = combine_cn(today, T1_UNLOCK_TIME)

    results: list[dict] = []
    for account in await repo.list_accounts():
        # 并发删账户（/me/accounts 删除、退赛本金回流、测试数据清理）会让列表里的
        # Account 变成孤儿：接着插 oms_roll 撞 fk_oms_roll_account_id_capital_account，
        # 整轮撮合被记成 failed（2026-12-04 现场）。写入前确认账户还在，不在就跳过。
        if await repo.get_account(account.id) is None:
            logger.warning("t1 roll: 账户 %s 已不存在，跳过", account.id)
            continue
        if await repo.get_roll(account.id, today) is not None:
            continue
        # 与撮合/撤单同序：先拿账户咨询锁再读改写持仓，避免读到成交中间态。
        # 拿不到说明账户正在记账，本轮跳过，下一轮/09:30 撮合轮次再补。
        if not await repo.try_lock_account(account.id):
            logger.info("t1 roll: 账户 %s 正在记账，本轮跳过", account.id)
            continue
        # 锁内重查判重（PR #292 评审 P3-4）：09:15 调度任务与 matcher 兜底轮次并发时，
        # 两个入口都能在锁外通过上面的判重；先拿到锁的那个提交后，后来者不重查就会
        # 撞 `oms_roll (account_id, trade_date)` 唯一约束，把整轮 roll 记成 failed。
        if await repo.get_roll(account.id, today) is not None:
            continue
        buys_before_unlock = await repo.count_trades(
            account.id, today, side=Side.BUY, before=unlock_cutoff
        )
        if buys_before_unlock > 0:
            await repo.add_roll(
                T1Roll(
                    account_id=account.id,
                    trade_date=today,
                    status="skipped",
                    skip_reason="t1.missed",
                )
            )
            results.append({"account_id": account.id, "status": "skipped"})
            continue
        bought_today = await repo.buy_qty_by_code(account.id, today)
        for position in await repo.list_positions(account.id):
            target = max(0, position.qty_total - bought_today.get(position.code, 0))
            # 只放不缩：可卖数量绝不因解锁而变小（多账户/重复调度下也是幂等的）
            if position.qty_available < target:
                await repo.update_position_available(
                    account.id, position.code, target
                )
        await repo.add_roll(
            T1Roll(account_id=account.id, trade_date=today, status="done")
        )
        results.append({"account_id": account.id, "status": "done"})
    await repo.commit()
    if results:
        logger.info("t1 roll: %s", results)
    return results
