"""触发引擎：评估 `armed` 保护腿 → 认领 → 下子单 → 回写（§3.2 / §3.4）。

三段式事务（和 `docs/design/execution-chain.md` §3.4 对齐）：

1. **认领**（短事务，`SELECT ... FOR UPDATE`）：`armed → firing`，`fire_seq += 1`，
   生成唯一 `child_idempotency_key`，并把同组兄弟置 `paused`；
2. **下单**（另一事务）：走 `place_order(origin="risk_trigger")`，只过市场/券商/账务闸门；
3. **回写**（短事务）：`firing → child_live` + `child_order_id`。

崩溃恢复：`firing` 超过 `FIRE_CLAIM_TIMEOUT_SECONDS` 视为孤儿，按
`child_idempotency_key` 查回子单——查到就回写，查不到就退回 `armed` **并保留该
幂等键**：下一轮认领复用同键、`fire_seq` 不再递增，慢提交的旧尝试即使随后落单，
也会被 `oms_order.idempotency_key` 的唯一约束/幂等回放合并成同一张子单，最坏
情况也只下一张。回 `armed` 且**必须换新键**的路径（子单已撤/废、业务拒单重试）
由调用方显式清空 `child_idempotency_key`，`_claim` 只在键为空时递增 `fire_seq`。
`_fire` 的回写带认领令牌（`fire_seq` + 幂等键）条件更新：令牌不匹配的旧尝试
不能覆盖新一轮的状态。
"""

from __future__ import annotations

import asyncio
import logging
import time as clock
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from app.core.config import Settings
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.errors import DomainError
from app.shared.kernel.time import is_continuous_trading, now_cn, trade_date_of
from app.shared.kernel.trading_rules import Side
from app.trading.application import orders as order_uc
from app.trading.application import protection
from app.trading.application.events import rejection_payload, triggered_event
from app.trading.application.orders import PlaceOrderCommand
from app.trading.domain.models import BookView, Order, OrderStatus, Position, QuoteView
from app.trading.domain.ports import MarketReadPort, TradingRepository
from app.trading.domain.trigger import (
    ActionPrice,
    Decision,
    OrderTrigger,
    QuoteObservation,
    TriggerContext,
    TriggerStatus,
    action_price,
    evaluate,
    record_quote_observation,
)

logger = logging.getLogger(__name__)

RepoScope = Callable[[], AbstractAsyncContextManager[TradingRepository]]

#: `firing` 卡死多久算孤儿（§3.4）。太短会把慢的 place_order 误判成崩溃。
FIRE_CLAIM_TIMEOUT_SECONDS = 30.0

#: 保护子单的排队优先级（§4.2：保护 10 < 条件单 50 < 普通 100）。
TRIGGER_ORDER_PRIORITY = 10

#: `child_live` 对账扫描的单轮候选上限（A1 第 11 轮 G11-1）。取满即按 id 游标轮转并
#: 留可观测记号，不让 `ORDER BY id ASC` 的定长前缀把尾部的待收口腿饿死。
CHILD_LIVE_RECONCILE_LIMIT = 50

#: 连续多少轮没有成功跑完算「引擎失效」（§5.12 风险第 1 行）。
#: 阈值 = 撮合周期 × 该倍数，默认 3s × 2 = 6s；不把 6 写死，改周期时自动跟着变。
PROTECTION_STALE_CYCLES = 2.0

ERROR_TEXT_LIMIT = 300


@dataclass(slots=True)
class TriggerRunSummary:
    """一轮触发扫描的结果（进 matcher health，供 selfcheck / 排障）。"""

    armed: int = 0
    fired: int = 0
    blocked: int = 0
    no_data: int = 0
    recovered: int = 0
    errors: int = 0
    gaps: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "armed": self.armed,
            "fired": self.fired,
            "blocked": self.blocked,
            "no_data": self.no_data,
            "recovered": self.recovered,
            "errors": self.errors,
            "gaps": list(self.gaps),
        }


async def _maybe_position(
    repo: TradingRepository, trigger: OrderTrigger
) -> Position | None:
    return await repo.get_position(trigger.account_id, trigger.code)


async def _try_lock_with_retry(
    repo: TradingRepository,
    account_id: UUID,
    *,
    attempts: int = 3,
    delay: float = 0.05,
) -> bool:
    """账户 advisory 的短重试：撮合/清算事务都很短，忙几次就跳过本轮，不阻塞。"""
    for attempt in range(attempts):
        if await repo.try_lock_account(account_id):
            return True
        if attempt + 1 < attempts:
            await asyncio.sleep(delay)
    return False


def _merge_committed(target: TriggerRunSummary, batch: TriggerRunSummary) -> None:
    """批次提交成功后才把计数并进整轮汇总（A1 第 11 轮 G11-3）。

    `_recover` 在批次 commit 之前逐腿累加 `recovered`；该 commit 抛错时整个事务回滚、
    库里一条没改，外层 `except` 却只 `errors += 1`、不回退已累加的计数——health、日志
    与事件负载就会向 ops 报「已恢复 N 条」而实况为 0（与第 4 轮 P2-C「commit 失败不
    合并结算汇总」同形）。因此恢复批次写进独立的暂存 `batch`，只有 `repo.commit()`
    正常返回才合并；批次中途抛错则暂存整体丢弃，整轮只记 `errors`。

    只合并 `recovered/blocked/no_data/errors` 与 `gaps`，**`armed`/`fired` 不参与合并**，
    理由是这两个计数不属于恢复批次、且合并会各自得出错值（A1 第 15 轮 A15-10）：
    `armed` 在 `run_once` 里由评估阶段**整体赋值** `summary.armed = len(armed)`，而该
    赋值发生在本函数之后——恢复批次若贡献过 `armed`，合并结果会先被写入、随后被那次
    赋值静默覆盖（今天 `_recover` 根本不写 `armed`，所以两种口径看不出差别，一旦有
    人给它加值就会拿到「看着对、实际被吃掉」的数）；`fired` 只在评估阶段的 `_fire`
    路径累加，恢复批次若也往里加，整轮的 `fired` 就从「本轮评估下出去几笔子单」变成
    「评估下有几笔 + 恢复补下有几笔」的混合值，与 health/selfcheck 对该字段的口径不符。
    """
    target.recovered += batch.recovered
    target.blocked += batch.blocked
    target.no_data += batch.no_data
    target.errors += batch.errors
    for gap in batch.gaps:
        if gap not in target.gaps:
            target.gaps.append(gap)


class TriggerEngine:
    """S1 触发引擎；只处理 `armed` 的保护腿，不评估条件单。"""

    def __init__(
        self,
        repo_scope: RepoScope,
        market: MarketReadPort,
        settings: Settings,
        *,
        calendar=None,
    ) -> None:
        self._repo_scope = repo_scope
        self._market = market
        self._settings = settings
        self._calendar = calendar
        #: 最近一次「整轮成功跑完」的时刻；engine 连续抛异常时它不再前进，
        #: `health()` 据此给出 stale，`place_order` 据此拒带 protect 的新 BUY。
        self._last_successful_cycle_at: datetime | None = None
        #: `child_live` 对账扫描的 id 游标（A1 第 11 轮 G11-1 乙）。上一轮取满单轮上限
        #: 就推到批尾、下一轮从其后接着扫，取不满则复位从头再来——纯公平轮转，进程内
        #: 状态即可（丢了最多少轮转一次，不影响收口正确性）。
        self._child_live_after_id: int | None = None
        #: 最近一次**完成的**对账扫描是否取满上限（1=那轮**可能**没扫完——取满按保守
        #: 记截断、不静默；进 `health()`）。本轮在扫描前就抛错时保留上轮值——它仍是
        #: 「最近一次扫描」的事实。窗口内可能全被锁内复核跳过、也可能恰好吃满但已
        #: 扫尽，故「取满」不是「未扫完」的必然证明（A1 第 13 轮 A13-12 措辞收窄）。
        self._child_live_capped = 0
        self._health: dict[str, object] = {
            "state": "never",
            "armed": 0,
            "fired": 0,
            "blocked": 0,
            "errors": 0,
            "last_error": None,
            "finished_at": None,
        }

    # ---------------------------------------------------------------- health
    def health(self, now: datetime | None = None) -> dict:
        """触发引擎健康快照（进 matcher health → selfcheck / risk_get）。

        `stale` 的判定口径（§5.12 风险第 1 行）：
        - 引擎没开（`protection_enabled=false`）→ 不 stale（no-op 谈不上失效）；
        - 非连续竞价时段 → 不 stale（本来就不该跑）；
        - 从未跑过一轮（state=never）→ 不 stale（无法区分「没轮到」和「跑挂了」）；
        - 跑过但最近一次成功已超过 `matcher_interval_seconds × 2` 个周期 → stale；
        - 跑过且一次都没成功过（state=error）→ stale。
        """
        current = now or now_cn()
        threshold = max(0.0, self._settings.matcher_interval_seconds * PROTECTION_STALE_CYCLES)
        last_ok = self._last_successful_cycle_at
        age = (
            max(0.0, (current - last_ok).total_seconds())
            if last_ok is not None
            else None
        )
        attempted = self._health.get("state") != "never"
        if (
            not self._settings.protection_enabled
            or not attempted
            or not self._protection_session_open(current)
        ):
            stale = False
        elif last_ok is None:
            stale = True
        else:
            stale = bool(age is not None and age > threshold)
        payload = dict(self._health)
        payload.update(
            {
                "last_ok_at": last_ok,
                "last_ok_age_seconds": round(age, 1) if age is not None else None,
                "stale": stale,
                "stale_threshold_seconds": round(threshold, 1),
                # 最近一次完成的 child_live 对账是否被单轮上限截断（A1 第 11 轮 G11-1）：
                # 恒有该键，从未扫过时为 0，便于 selfcheck 直接读。
                "reconcile_capped": self._child_live_capped,
            }
        )
        return payload

    def _protection_session_open(self, now: datetime) -> bool:
        """同步版「当前是否连续竞价」——给 health 用，避免为一个布尔再开一整个异步 scope。

        与 `_session_open` 对「今天」的口径一致：今天的交易日判定走离线休市表
        （`TradingCalendar.is_trading_day` 对 `d >= today` 也是这么做的）。
        """
        if self._settings.matcher_force_session:
            return True
        if not is_trading_day(trade_date_of(now)):
            return False
        return is_continuous_trading(now)

    def _record(
        self,
        summary: TriggerRunSummary,
        *,
        started: float,
        error: str | None,
        now: datetime,
    ) -> None:
        # 只有「整轮跑完」才刷新成功时刻：单条 trigger 抛异常只累加 errors，
        # 引擎整体仍在工作，不应当成 stale 去拦新 BUY。
        if error is None:
            self._last_successful_cycle_at = now
        self._health = {
            "state": "error" if error else "ok",
            "armed": summary.armed,
            "fired": summary.fired,
            "blocked": summary.blocked,
            "no_data": summary.no_data,
            "recovered": summary.recovered,
            "errors": summary.errors,
            "last_error": error,
            "duration_ms": round((clock.monotonic() - started) * 1000, 1),
            "finished_at": now,
        }

    # ---------------------------------------------------------------- 主体
    async def run_once(self, now: datetime) -> TriggerRunSummary:
        summary = TriggerRunSummary()
        if not self._settings.protection_enabled:
            return summary
        started = clock.monotonic()
        error: str | None = None
        try:
            async with self._repo_scope() as repo:
                # 恢复批次先进暂存汇总，`commit()` 成功后才并回整轮（第 11 轮 G11-3）：
                # 提交抛错时事务回滚、库里一条没改，此时 `recovered` 不该已经计数。
                staged = TriggerRunSummary()
                await self._recover(repo, now, staged)
                await repo.commit()
                _merge_committed(summary, staged)
            if not await self._session_open(now):
                # 非连续竞价不评估：集合竞价/午休的价格不是可执行价（§5.4.8）
                self._record(summary, started=started, error=None, now=now)
                return summary
            async with self._repo_scope() as repo:
                armed = await repo.list_triggers_by_status(
                    [TriggerStatus.ARMED], limit=self._settings.matcher_batch_size
                )
                # 停用/软删 agent 的保护腿不评估、不认领（PR #344 评审 F4）：认证层
                # 已经挡住它的新请求，ARMED 腿却还能在下一轮行情里生成子单——停用
                # 只停了「下单」没停「保护单」。一次性批量查（每轮至多几个 agent），
                # 命中即跳过；腿保持 ARMED 不改状态（disabled/软删都是终态，不会复活）。
                blocked_agents: dict[UUID, str] = {}
                for trigger in armed:
                    if trigger.agent_id is None or trigger.agent_id in blocked_agents:
                        continue
                    reason = await repo.agent_access_block_reason(trigger.agent_id)
                    if reason is not None:
                        blocked_agents[trigger.agent_id] = reason
                positions = {
                    (t.account_id, t.code): await _maybe_position(repo, t)
                    for t in armed
                    if t.agent_id not in blocked_agents
                }
                await repo.commit()
            summary.armed = len(armed)
            for trigger in armed:
                block = (
                    blocked_agents.get(trigger.agent_id)
                    if trigger.agent_id is not None
                    else None
                )
                if block is not None:
                    summary.blocked += 1
                    gap = f"trigger:{block}"
                    if gap not in summary.gaps:
                        summary.gaps.append(gap)
                    continue
                try:
                    await self._evaluate_one(
                        trigger, positions.get((trigger.account_id, trigger.code)), now, summary
                    )
                except Exception as exc:
                    summary.errors += 1
                    summary.gaps.append(f"trigger:{trigger.id}:{type(exc).__name__}")
                    logger.exception("trigger %s evaluation failed", trigger.id)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            summary.errors += 1
            logger.exception("trigger engine round failed")
        self._record(summary, started=started, error=error, now=now)
        if error:
            self._health["last_error"] = error[:ERROR_TEXT_LIMIT]
        return summary

    async def _session_open(self, now: datetime) -> bool:
        if self._settings.matcher_force_session:
            return True
        if self._calendar is not None:
            calendar = await self._calendar.get_calendar()
            if not calendar.is_trading_day(trade_date_of(now)):
                return False
        return is_continuous_trading(now)

    async def _fetch(
        self, code: str
    ) -> tuple[QuoteView | None, BookView | None]:
        try:
            quote = await self._market.quote(code)
        except Exception:  # noqa: BLE001 - 行情失败按缺数据处理（缺口留给 evaluate 记 reason）
            quote = None
        try:
            book = await self._market.book(code)
        except Exception:  # noqa: BLE001
            book = None
        return quote, book

    async def _evaluate_one(
        self,
        trigger: OrderTrigger,
        position: Position | None,
        now: datetime,
        summary: TriggerRunSummary,
    ) -> None:
        quote, book = await self._fetch(trigger.code)
        qty = trigger.reserved_qty or trigger.qty
        ctx = TriggerContext(
            now=now,
            quote=quote,
            book=book,
            position_qty=position.qty_total if position else 0,
            sellable_qty=position.sellable_qty if position else 0,
            qty=qty,
            side=Side.SELL,
            can_fire=True,
            quote_max_age=self._settings.risk_quote_max_age_seconds,
            book_skew_max_seconds=self._settings.auction_quote_book_max_skew_seconds,
        )
        decision = evaluate(trigger.trigger_spec, ctx)
        if decision.action is Decision.WAIT:
            await self._touch_observation(trigger, quote, now, block=None)
            return
        if decision.action is Decision.NO_DATA:
            summary.no_data += 1
            await self._touch_observation(trigger, quote, now, block=decision.reason)
            return
        if not decision.fire:
            summary.blocked += 1
            await self._touch_observation(trigger, quote, now, block=decision.reason)
            return

        # ---- 条件满足：算价 → 认领 → 下单 → 回写 ----
        if quote is None or book is None:
            summary.blocked += 1
            await self._touch_observation(trigger, quote, now, block="quote.missing")
            return
        action = action_price(trigger.action_spec, Side.SELL, trigger.code, quote, book)
        if action.price is None:
            summary.blocked += 1
            await self._touch_observation(
                trigger, quote, now, block=action.block_reason or "price_band.unavailable"
            )
            return
        claimed = await self._claim(trigger, quote, now)
        if claimed is None:
            return  # 被别的 worker 抢先 / 状态已变
        summary.fired += 1
        await self._fire(
            claimed,
            action.price,
            now,
            summary,
            action=action,
            quote=quote,
            book=book,
            position_qty=ctx.position_qty,
            sellable_qty=ctx.sellable_qty,
        )

    async def _touch_observation(
        self,
        trigger: OrderTrigger,
        quote: QuoteView | None,
        now: datetime,
        *,
        block: str | None,
    ) -> None:
        """记录本轮观察到的行情身份/价格/封单量和阻断原因（不改状态）。"""
        if trigger.id is None:
            return
        async with self._repo_scope() as repo:
            fresh = await repo.get_trigger_for_update(trigger.id)
            if fresh is None or fresh.status is not TriggerStatus.ARMED:
                await repo.commit()
                return
            if quote is not None:
                record_quote_observation(fresh, QuoteObservation.of(quote))
            fresh.last_block_reason = block
            fresh.last_block_at = now if block else None
            fresh.updated_at = now
            await repo.save_trigger(fresh)
            await repo.commit()

    async def _claim(
        self, trigger: OrderTrigger, quote: QuoteView, now: datetime
    ) -> OrderTrigger | None:
        """短事务认领：`armed → firing`，并发下只有一个 worker 拿到。"""
        if trigger.id is None:
            return None
        async with self._repo_scope() as repo:
            # 认领会同时改本腿与 OCO 兄弟腿的 trigger 行（`pause_siblings`）。不拿
            # 账户 advisory 时，清算的「trigger 行 → 持仓行」与两条腿的「trigger
            # → trigger」会成环（head/base 真库均实测 40P01）。与撮合/下单/撤单/
            # 清算同序：先 advisory 再行锁；拿不到按账户忙碌跳过本轮，不写任何状态。
            if not await repo.try_lock_account(trigger.account_id):
                await repo.commit()
                return None
            fresh = await repo.get_trigger_for_update(trigger.id)
            if fresh is None or fresh.status is not TriggerStatus.ARMED:
                await repo.commit()
                return None
            if (fresh.reserved_qty or fresh.qty) <= 0:
                await repo.commit()
                return None
            # 认领令牌 = (fire_seq, child_idempotency_key)。列上还留着键 = 上一轮
            # 认领**确认没有子单落库**后退回 armed（`_recover_one` 超时分支 /
            # `release_claim` 锁竞争分支），本轮复用同键：旧尝试若其实只是提交慢，
            # 随后落的子单会被幂等回放/唯一约束合并，不会出第二张。需要「明确换新
            # 尝试」的路径（子单已撤/废、业务拒单重试）都由调用方先清空键再回 armed。
            if fresh.child_idempotency_key is None:
                fresh.fire_seq += 1
                fresh.child_idempotency_key = f"protect:{fresh.id}:{fresh.fire_seq}"
            fresh.status = TriggerStatus.FIRING
            fresh.triggered_at = now
            fresh.firing_since = now
            # 认领与观察同一口径：触发单上留的是「这条子单是按哪条行情认领的」。
            record_quote_observation(fresh, QuoteObservation.of(quote))
            fresh.last_block_reason = None
            fresh.last_block_at = None
            fresh.updated_at = now
            await repo.save_trigger(fresh)
            await protection.pause_siblings(repo, fresh, now=now)
            await repo.commit()
            return fresh

    async def _fire(
        self,
        trigger: OrderTrigger,
        price: Decimal,
        now: datetime,
        summary: TriggerRunSummary,
        *,
        action: ActionPrice | None = None,
        quote: QuoteView | None = None,
        book: BookView | None = None,
        position_qty: int = 0,
        sellable_qty: int = 0,
    ) -> None:
        qty = trigger.reserved_qty or trigger.qty
        async with self._repo_scope() as repo:
            # 保护子单继承父单的试验/打法归属（item 635）：平仓卖出不受试验
            # 暂停/停用限制，但归属随成交与评价链路延续，不能丢。
            parent_trial: tuple[int | None, str | None, int | None] = (
                None,
                None,
                None,
            )
            parent: Order | None = None
            if trigger.parent_order_id is not None:
                try:
                    parent = await repo.get_order(trigger.parent_order_id)
                except DomainError:
                    parent = None
                if parent is not None:
                    parent_trial = (
                        parent.trial_budget_id,
                        parent.playbook_key,
                        parent.playbook_version,
                    )
            # 策略归属（item 641 S3）：保护/退出子单继承父单的 strategy 三列。
            parent_strategy: tuple[int | None, int | None, int | None] = (
                None,
                None,
                None,
            )
            if parent is not None:
                parent_strategy = (
                    parent.strategy_rule_id,
                    parent.strategy_version_id,
                    parent.strategy_signal_id,
                )
            cmd = PlaceOrderCommand(
                code=trigger.code,
                side=str(Side.SELL),
                price=price,
                qty=qty,
                reason=f"保护单触发（{trigger.kind}）",
                idempotency_key=trigger.child_idempotency_key,
                agent_id=trigger.agent_id,
                account_id=trigger.account_id,
                origin="risk_trigger",
                parent_trigger_id=trigger.id,
                priority=TRIGGER_ORDER_PRIORITY,
                trial_budget_id=parent_trial[0],
                playbook_key=parent_trial[1],
                playbook_version=parent_trial[2],
                strategy_rule_id=parent_strategy[0],
                strategy_version_id=parent_strategy[1],
                strategy_signal_id=parent_strategy[2],
            )
            try:
                result = await order_uc.place_order(
                    repo,
                    self._market,
                    self._settings,
                    cmd,
                    principal_id=None,
                    now=now,
                    trial_guard=getattr(repo, "trial_guard", None),
                    strategy_guard=getattr(repo, "strategy_guard", None),
                )
            except DomainError as exc:
                if exc.code == "account.busy":
                    # 内部锁竞争不是业务拒单（评审 324F-2R6X）：退回认领、下一轮
                    # 再试，不消耗 retry_count、不投拒单/触发事件。连续 4 次纯锁
                    # 竞争不该把保护腿打成 rejected。
                    await self._release_claim(repo, trigger, now, summary)
                    return
                reason_code = exc.code or "trigger.rejected"
                # 拒单回写会改本腿 + OCO 兄弟腿（`on_child_rejected` →
                # `resume_siblings`），与认领/清算一样需要账户 advisory；拿不到就
                # 先不动状态（保持 firing），由 `_recover` 在超时后退回 armed。
                if not await _try_lock_with_retry(repo, trigger.account_id):
                    summary.blocked += 1
                    summary.gaps.append(f"trigger:{trigger.id}:account.busy")
                    return
                # advisory 内重读：并发清算可能已把这条腿改成 cancelled；用认领时的
                # 旧对象回写 armed/rejected 会把它复活（子单随后被归档作废）。令牌
                # （fire_seq + 幂等键）不匹配 = 这不是本轮认领的回写，同样不动状态。
                fresh = (
                    await repo.get_trigger_for_update(trigger.id)
                    if trigger.id
                    else None
                )
                if (
                    fresh is None
                    or fresh.status is not TriggerStatus.FIRING
                    or not self._same_claim(fresh, trigger)
                ):
                    await repo.commit()
                    return
                await protection.on_child_rejected(
                    repo, fresh, now=now, reason=reason_code
                )
                await protection.resume_siblings(repo, fresh, now=now)
                # 执行链 §8.2 / I8：子单被拒的结果与触发状态同一事务落事件；
                # 同一 fire_seq 的崩溃重放由 dedupe 兜住。
                await repo.emit(
                    triggered_event(
                        trigger=trigger,
                        as_of=now,
                        child_order_id=None,
                        child_status="rejected",
                        action=action,
                        quote=quote,
                        book=book,
                        position_qty=position_qty,
                        sellable_qty=sellable_qty,
                        sibling_trigger_id=await self._sibling_trigger_id(
                            repo, trigger
                        ),
                        rejection=rejection_payload(
                            reason_code=reason_code,
                            message=exc.message,
                            detail=exc.detail,
                        ),
                        gaps=None if quote is not None else ["quote.unavailable"],
                    )
                )
                await repo.commit()
                summary.gaps.append(f"trigger:{trigger.id}:{exc.code}")
                return
            order_id = (result.fact or {}).get("id")
            fact_status = (result.fact or {}).get("status")
            # 取锁口径（A1 第 7 轮 A7-1；第 9 轮 G9-1 订正前版假陈述——「状态+令牌
            # 守卫」只兜住一个方向：place_order 在 `orders.py` 尾部即 commit，事务级
            # advisory 随提交释放，正常路径回到这里时同样不持锁——「重复获取按引用
            # 计数恒真」只对 place_order 尚未提交的分支成立）：
            # - 幂等重放（result.extra["duplicate"]）：place_order 走取 advisory
            #   之前的早返回、或 23505 回滚后回读，本事务无锁且无未提交写；重放
            #   统一先取 advisory（下方门），其中 cancelled/expired 分支经
            #   `on_child_terminal` → `resume_siblings` 可跨兄弟腿写，filled 分支
            #   只写本腿一行。必须与认领/拒单回写/恢复同序「先 advisory 再行锁」，
            #   否则和「持 advisory 等本腿行锁」的并发路径成环（第 6 轮 P2-①）。
            #   拿不到锁保持 firing 不动，腿与事件由 `_recover_one` 超时收口
            #   （崩溃补发同 dedupe 键）。
            # - 正常新下单（非 duplicate）：子单已随 place_order 的事务提交，fact
            #   恒为 submitted（下单=入队非成交），回写只是本腿单行叶子写 + 事件
            #   insert，不重取 advisory——重取会把「子单已提交、腿待回写」的窗口挂
            #   到账户锁竞争上：锁被占时整轮回写跳过，腿停在 firing、无子单引用也
            #   无触发事件，只能等 `_recover_one` 按 `FIRE_CLAIM_TIMEOUT_SECONDS`
            #   超时补发（第 7 轮评审探针实测 blocked=1、约 30s+ 一个 matcher 周期
            #   自愈）。回写不重读子单实况：对方（matcher `settle_fills` /
            #   `cancel_order_locked`）若在「child_order_id 未回写落库」的窗口内把
            #   子单推进到终态，其 `get_trigger_by_child_order` 反查拿不到腿、保护
            #   联动整条跳过；状态+令牌守卫挡不住这一方向——本轮认领仍处 firing、
            #   令牌相符，腿照旧被写成 child_live 挂在已终结的子单上。该错配由
            #   `_recover` 末尾的 child_live 对账扫描收口（第 9 轮 G9-1）：待收口数在
            #   单轮候选上限内时下一轮即收敛到与正常联动同一稳态；取满上限时尾部腿要
            #   按 id 游标轮转再等若干轮，并留 `child_live.capped` 记号（第 11 轮
            #   G11-1），所以不写「最迟一个恢复周期」。事件 dedupe 键含 fire_seq，
            #   不重复唤醒。
            if (result.extra or {}).get("duplicate") and not await _try_lock_with_retry(
                repo, trigger.account_id
            ):
                summary.blocked += 1
                summary.gaps.append(f"trigger:{trigger.id}:account.busy")
                return
            fresh = await repo.get_trigger_for_update(trigger.id) if trigger.id else None
            # 只推进「仍处于本轮 firing 认领」的回写（状态 + 认领令牌双条件）：
            # 并发清算可能已把这条腿改成 cancelled（无条件回写 CHILD_LIVE 会复活它，
            # 子单由清算的撤单/归档兜底）；`_recover_one` 超时退 armed、新一轮已用
            # 不同令牌重新认领时，旧尝试的回写也不能覆盖新一轮的状态。
            if (
                fresh is not None
                and fresh.status is TriggerStatus.FIRING
                and self._same_claim(fresh, trigger)
            ):
                if fact_status == "filled":
                    # 幂等重放到已成交的旧子单（旧尝试迟到提交后已成交）：
                    # 与 `_recover_one` 的崩溃补发同一口径直接落终态，不回写
                    # child_live（那条腿已经没有可等的成交了）。
                    fresh.status = TriggerStatus.FILLED
                    fresh.reserved_qty = 0
                    fresh.child_order_id = order_id
                    fresh.firing_since = None
                    fresh.updated_at = now
                    await repo.save_trigger(fresh)
                elif fact_status in ("cancelled", "expired"):
                    # 幂等重放到已撤/废的子单：先落 child_live 再走既有
                    # `on_child_terminal`（回 armed 重试 / 超次数 rejected，并
                    # resume OCO 兄弟腿），不留「腿挂着死子单」的孤儿形态。
                    fresh.status = TriggerStatus.CHILD_LIVE
                    fresh.child_order_id = order_id
                    fresh.firing_since = None
                    fresh.updated_at = now
                    await repo.save_trigger(fresh)
                    child_order = (
                        await repo.get_order(order_id) if order_id is not None else None
                    )
                    if child_order is not None:
                        await protection.on_child_terminal(
                            repo, fresh, child_order, now=now
                        )
                else:
                    fresh.status = TriggerStatus.CHILD_LIVE
                    fresh.child_order_id = order_id
                    fresh.firing_since = None
                    fresh.updated_at = now
                    await repo.save_trigger(fresh)
            await repo.emit(
                triggered_event(
                    trigger=trigger,
                    as_of=now,
                    child_order_id=order_id,
                    child_status="submitted",
                    action=action,
                    quote=quote,
                    book=book,
                    position_qty=position_qty,
                    sellable_qty=sellable_qty,
                    sibling_trigger_id=await self._sibling_trigger_id(repo, trigger),
                    gaps=None if quote is not None else ["quote.unavailable"],
                )
            )
            await repo.commit()

    @staticmethod
    def _same_claim(fresh: OrderTrigger, claimed: OrderTrigger) -> bool:
        """重读行是否仍是 `claimed` 那一轮认领：认领令牌逐项对齐才算。

        令牌 = `(fire_seq, child_idempotency_key)`。recover 保留键复用时两者同值、
        视为同一轮尝试（幂等回放合并子单）；任何清了键/进了新 seq 的路径都会让
        旧尝试的回写失效，防止迟到提交覆盖新一轮的状态。
        """
        return (
            fresh.fire_seq == claimed.fire_seq
            and fresh.child_idempotency_key == claimed.child_idempotency_key
        )

    async def _release_claim(
        self,
        repo: TradingRepository,
        trigger: OrderTrigger,
        now: datetime,
        summary: TriggerRunSummary,
    ) -> None:
        """子单撞上账户锁竞争：退回认领，不消耗重试次数、不投事件（324F-2R6X）。

        `account.busy` 来自撮合/清算的短事务持有 advisory，不是业务拒单；按拒单
        回写会让连续几次纯锁竞争把保护腿打成 `rejected`（重试预算被内部竞争吃光）。
        拿不到 advisory 时保持 `firing`，由 `_recover` 超时后退回 `armed`——同样
        不消耗 `retry_count`、不投拒单事件。
        """
        if not await _try_lock_with_retry(repo, trigger.account_id):
            summary.blocked += 1
            summary.gaps.append(f"trigger:{trigger.id}:account.busy")
            return
        fresh = await repo.get_trigger_for_update(trigger.id) if trigger.id else None
        # 令牌守卫同 `_fire`：迟到的 release 不能退回「别人已重新认领」的腿。
        if (
            fresh is None
            or fresh.status is not TriggerStatus.FIRING
            or not self._same_claim(fresh, trigger)
        ):
            await repo.commit()
            return
        await protection.release_claim(repo, fresh, now=now)
        await protection.resume_siblings(repo, fresh, now=now)
        await repo.commit()
        summary.blocked += 1
        summary.gaps.append(f"trigger:{trigger.id}:account.busy")

    async def _sibling_trigger_id(
        self, repo: TradingRepository, trigger: OrderTrigger
    ) -> int | None:
        """OCO 同组另一条腿的 id（没有组就 None），供 agent 关联兄弟单状态。"""
        if trigger.oco_group is None:
            return None
        for sibling in await repo.list_triggers_by_oco_group(trigger.oco_group):
            if sibling.id != trigger.id:
                return sibling.id
        return None

    # ---------------------------------------------------------------- 恢复
    async def _recover(
        self, repo: TradingRepository, now: datetime, summary: TriggerRunSummary
    ) -> None:
        for trigger in await repo.list_triggers_by_status(
            [TriggerStatus.FIRING], limit=50
        ):
            if trigger.firing_since is None:
                continue
            stale = (now - trigger.firing_since).total_seconds()
            if stale <= FIRE_CLAIM_TIMEOUT_SECONDS:
                continue
            if await self._recover_one(repo, trigger, now, summary):
                summary.recovered += 1
        await self._reconcile_live_legs(repo, now, summary)

    async def _reconcile_live_legs(
        self, repo: TradingRepository, now: datetime, summary: TriggerRunSummary
    ) -> None:
        """`child_live` 腿的对账扫描（A1 第 9 轮 G9-1 / 第 11 轮 G11-1、G11-2）。

        两类待收口形态，都在 SQL 侧一次筛出（第 11 轮 G11-1 甲：谓词下推，见
        `list_child_live_legs_to_reconcile`），不再「先取 50 条再在 Python 侧丢掉在途的」：

        1. **终态错配**——腿挂着的子单已到 `filled/cancelled/expired`，腿却还停在
           `child_live`。`_fire` 正常回写按 `place_order` 的入队快照落库、不重读子单
           实况；另一会话若在 `child_order_id` 未回写的窗口内终结子单，其
           `get_trigger_by_child_order` 反查拿不到腿、保护联动整条跳过，留下这种稳态
           错配。按 `on_child_terminal` 既有口径流转：已成交 → `filled` 且预留清零
           （保留子单引用）；撤/废且仍有余仓 → 回 `armed` 重试（预留按余仓校正，
           G11-2）并 resume 兄弟腿；无仓或超出重试预算 → `rejected` 并 resume 兄弟腿。
           对方会话在我们回写前已完整提交的变体（第 8 轮 O-1）同被本扫描覆盖：判定只
           看扫描时刻的库内状态，与对方提交相对回写的先后无关。
        2. **预留超发**——子单仍在途，腿的 `reserved_qty` 却已超过 `position.qty_total`
           （部分成交落在腿仍 `firing` 的窗口时，`reconcile_position` 只看
           `[armed, paused, child_live]`、看不见本腿，预留因此从没被缩）。锁内按余仓
           重算整组预留：候选腿自身只改 `reserved_qty`、不动状态、不提前终结（G11-2）。
           「不动状态」只对被扫的候选腿成立——同一路径经 `reconcile_position` 还会按
           §5.6 重算本轮重算集合内其余腿（含整组并入补取的腿；A1 第 17 轮 Q9 措辞
           订正：整组并入后重算集合已不等于取数窗口的截断集），同组/后组的
           `armed`/`paused` 兄弟腿在 `keep == 0` 时会被落 `cancelled`
           （`expires_reason=position_closed`），本扫描可以改其它腿的状态（A1 第 13
           轮 A13-2 订正）。
           持仓行不存在的腿不进这一判据——那种形态由评估侧 `t1.unsellable` 与 matcher
           的 `reconcile_position` 负责，扫描不在此替它们终结活腿。

        候选带 id 游标轮转（第 11 轮 G11-1 乙）：上一轮取满 `CHILD_LIVE_RECONCILE_LIMIT`
        就把游标推到批尾、下一轮从其后接着扫，取不满则复位从头再来。否则「前一批账户
        advisory 被占 → 本轮整体跳过」的腿会靠 `ORDER BY id ASC` 反复占满同一个窗口，
        尾部的待收口腿永远进不来。取满上限意味着本轮**可能**没扫完（保守推断，不是
        必然事实——见属性注释），因此记 `trigger:child_live.capped` gap 并把
        `health()["reconcile_capped"]` 置 1——
        被截断不静默，也据此说明收敛时间没有「最迟一个恢复周期」那种绝对保证。
        """
        candidates = await repo.list_child_live_legs_to_reconcile(
            after_id=self._child_live_after_id, limit=CHILD_LIVE_RECONCILE_LIMIT
        )
        tail_id = candidates[-1].id if candidates else None
        if len(candidates) >= CHILD_LIVE_RECONCILE_LIMIT and tail_id is not None:
            self._child_live_after_id = tail_id
            self._child_live_capped = 1
            # A1 第 17 轮 Q6：第 15 轮 A15-2 的「`summary.gaps` 追加同形去重」只落在
            # 未覆盖分支；`capped` 是常量串、非 id 作用域，同轮本也只该出现一次。
            # summary 由调用方传入、生命周期可跨轮（`_recover` 的 summary 不是被约束
            # 一轮一次的性质）：裸 append 会在跨轮复用时每轮重复计一次，被 health 与
            # selfcheck 读成「截断发生了 N 次」。改为与 `run_once` 账户忙分支 /
            # `_merge_committed` 同一去重写法。
            if "trigger:child_live.capped" not in summary.gaps:
                summary.gaps.append("trigger:child_live.capped")
        else:
            self._child_live_after_id = None
            self._child_live_capped = 0
        for trigger in candidates:
            if await self._reconcile_live_leg(repo, trigger, now, summary):
                summary.recovered += 1

    async def _reconcile_live_leg(
        self,
        repo: TradingRepository,
        trigger: OrderTrigger,
        now: datetime,
        summary: TriggerRunSummary,
    ) -> bool:
        """单腿对账。锁序与 `_recover_one` 全同：先账户 advisory、再本腿行锁，
        不引入反向边；advisory 拿不到本轮整体跳过（腿保持 child_live，下一轮恢复
        再来，自愈），不写任何状态。收口不补发事件：触发事件已随 `_fire` 回写投出，
        订单级事件（成交/撤单）属于对方事务，重发只会靠 dedupe 键丢弃、徒增噪声。

        候选是「快照时刻」的判断，锁内一律重读复核（第 9 轮同口径）：子单可能刚被别的
        会话推进、持仓可能刚被买回补齐，复核不过就本轮对这条腿零写入。
        """
        if not await repo.try_lock_account(trigger.account_id):
            summary.blocked += 1
            summary.gaps.append(f"trigger:{trigger.id}:account.busy")
            return False
        fresh = await repo.get_trigger_for_update(trigger.id) if trigger.id else None
        if fresh is None or fresh.status is not TriggerStatus.CHILD_LIVE:
            return False
        child = (
            await repo.get_order(fresh.child_order_id)
            if fresh.child_order_id is not None
            else None
        )
        if child is not None and not child.status.is_open:
            # 形态 1：终态错配 → 既有 `on_child_terminal` 口径收口。
            await protection.on_child_terminal(repo, fresh, child, now=now)
            return True
        if child is None:
            # 子单行不见了（快照后被物理清理，理论分支）：不猜，留给恢复主路径。
            return False
        position = await repo.get_position(fresh.account_id, fresh.code)
        if position is None:
            return False
        if (fresh.reserved_qty or 0) > position.qty_total:
            # 形态 2：预留超发 → 按余仓重算整组预留（`reconcile_position` 对 child_live
            # 腿正是「只同步预留、终态交 on_child_*」的口径，同账户同代码的其它组也
            # 一并按从旧到新的余量分配，避免本组挤占）。A1 第 13 轮 A13-1：取数窗口
            # 是账户活跃腿 id 降序前 200 条（跨代码共享），同账户活跃腿超过 200 时
            # 本腿会被挤出窗口、整条路径零写入——此前仍无条件 `return True` 被计入
            # `recovered`，与本头 G11-3「计数=已提交真实回写」口径相悖。现把本腿 id
            # 交给 `reconcile_position` 定向补取，仅当本腿确已进入重算集合才计数；
            # 未覆盖则记 gap、不计数。
            # 覆盖判定按「焦点所在的整个 OCO 组」计（A1 第 15 轮 A15-1）：`reconcile_position`
            # 补取焦点时一并取回同组活跃兄弟腿，所以 covered=True 意味着整组都参与了
            # 重算、组预留按全组真实值取 max。**它不等于「该账户该码全部腿收口」**：
            # 被窗口挤出的其它组腿本轮零写入、且不留痕（这一形态既不是 capped 也不是
            # uncovered，三形态的划分与后续改造指向见 `docs/trading-engine.md` 的
            # child_live 对账节与 changelog 第 15 轮段 A15-3/A15-9）。
            covered = await protection.reconcile_position(
                repo,
                fresh.account_id,
                fresh.code,
                position,
                now=now,
                focus_trigger_id=fresh.id,
            )
            if not covered:
                gap = f"trigger:{fresh.id}:reconcile.uncovered"
                if gap not in summary.gaps:
                    summary.gaps.append(gap)
                return False
            return True
        return False

    async def _recover_one(
        self,
        repo: TradingRepository,
        trigger: OrderTrigger,
        now: datetime,
        summary: TriggerRunSummary,
    ) -> bool:
        """单腿超时恢复。返回 True = 本轮对这条腿做了真实回写。

        A1 第 3 轮 P2：死子单分支要按 `on_child_terminal` 既有口径收 OCO 兄弟腿
        （`resume_siblings`）——认领已把兄弟腿置 `paused`，不收口它就永远出不去。
        A1 第 21 轮甲：无子单分支收同一口径（第 3 轮只改了死子单分支，无子单分支
        当时按「租约复用故不 resume」留在册，第 20 轮两路复评并批判 P1、本轮收口）。
        兄弟腿行写必须与认领/清算同序「先账户 advisory 再行锁」，否则会和
        「持 advisory 等本腿行锁」的认领成环；advisory 拿不到本轮整体跳过
        （腿保持 firing，下一轮恢复再来，自愈），不写任何状态。
        """
        if not await repo.try_lock_account(trigger.account_id):
            summary.blocked += 1
            summary.gaps.append(f"trigger:{trigger.id}:account.busy")
            return False
        fresh = await repo.get_trigger_for_update(trigger.id) if trigger.id else None
        if fresh is None or fresh.status is not TriggerStatus.FIRING:
            return False
        child = None
        if fresh.child_idempotency_key:
            child = await repo.find_order_by_idempotency(fresh.child_idempotency_key)
        if child is None:
            # 子单没落库：退回 armed 并**保留 `child_idempotency_key`**——`fire_seq`
            # 与键都不动，下一轮 `_claim` 复用同键：若旧尝试只是提交慢于超时、随后
            # 落单，place_order 的幂等回放/`uq_oms_order_idempotency_key` 会把它与
            # 新尝试合并成同一张子单，不会产生第二笔同腿子单（§3.4 租约口径）。
            # A1 第 19 轮 P1-1：与死子单分支 / `on_child_rejected` / `release_claim`
            # 同一口径——回 armed 前按余仓夹预留。`firing` 腿不在
            # `reconcile_position` 的重算状态集合里，认领窗口内的部分成交/人工卖出
            # 从不缩本腿预留；不夹就带着「预留 > 余仓」回 armed，下一轮
            # `_evaluate_one` 取 `qty = reserved_qty or qty` 恒被 `t1.unsellable`
            # 拦住，保护静默不出单且无状态变化可查。死子单分支的持仓取数在下方
            # 分支之后才发生、本分支先返回，故在此按同一 `_maybe_position` 口径
            # 另取一次；持仓行不存在时不夹（与 `release_claim` /
            # `on_child_rejected` 同口径——A1 第 21 轮戊订正：`on_child_terminal`
            # 缺行时 `has_position` 为假、直接落 `rejected`，没有「回 armed 且不夹」
            # 这条臂，不引作本口径先例）。
            position = await _maybe_position(repo, fresh)
            fresh.status = TriggerStatus.ARMED
            fresh.firing_since = None
            if position is not None:
                fresh.reserved_qty = min(
                    fresh.reserved_qty or fresh.qty, position.qty_total
                )
            fresh.updated_at = now
            await repo.save_trigger(fresh)
            # A1 第 21 轮甲（P1）：无子单分支与死子单分支 / `release_claim` 同口径
            # resume OCO 兄弟腿——认领时被 `pause_siblings` 置 `paused` 的腿不会自己
            # 回来；本腿此后若不再触发，另一条保护腿就永久停在 `paused`，不进评估
            # 也不出单。resume 只改兄弟腿状态（paused→armed），不为本腿产生第二笔
            # 子单：键复用与幂等回放发生在**本腿**的 `place_order` 路径，兄弟腿是
            # 另一条腿、另有自己的键。即便兄弟腿抢先认领把本腿挤回 `paused`，也不会
            # 出现两笔卖单同时挂在同一持仓上：任一腿的卖单在 `place_order` 报单时就
            # 冻结 `position.frozen_qty`（`orders.py:1318`），另一腿的评估
            # （`t1.unsellable`）与下单（`risk.insufficient_position`，
            # `orders.py:1162-1169`）都被 `sellable_qty`（`domain/models.py:228-229`）
            # 拦住——前提是同组两腿建腿 `qty` 相同（`protection.py:373`）、组预留按
            # max 只占一份（`reconcile_position` 的 `_group_reserved`）。
            await protection.resume_siblings(repo, fresh, now=now)
            logger.warning("trigger %s firing 超时且无子单，退回 armed（保留幂等键）", fresh.id)
            return True
        # 崩溃补发（§8.8 风险 1）：子单已确定但 `_fire` 没来得及提交事件。
        # 同一 `fire_seq` 的 dedupe_key 让「其实已经发过」的补发被事件中枢丢掉。
        position = await _maybe_position(repo, fresh)
        await repo.emit(
            triggered_event(
                trigger=fresh,
                as_of=now,
                child_order_id=child.id,
                child_status="submitted",
                action=ActionPrice(
                    price=child.price, requested=child.price, clamped=False
                ),
                position_qty=position.qty_total if position else 0,
                sellable_qty=position.sellable_qty if position else 0,
                sibling_trigger_id=await self._sibling_trigger_id(repo, fresh),
                gaps=["trigger:recovered"],
            )
        )
        if child.status is OrderStatus.FILLED:
            fresh.status = TriggerStatus.FILLED
            fresh.reserved_qty = 0
            fresh.child_order_id = child.id
            fresh.firing_since = None
            await repo.save_trigger(fresh)
            return True
        if child.status.is_open:
            fresh.status = TriggerStatus.CHILD_LIVE
            fresh.child_order_id = child.id
            fresh.firing_since = None
            await repo.save_trigger(fresh)
            return True
        # 子单已撤/废：回 armed 重试（次数上限与正常终态一致）。该键对应的子单已
        # 终结且**留在库里**——必须清键，让下一轮 `_claim` 换新 `fire_seq`/新键，
        # 否则幂等回放会命中这张死子单、腿永远出不去新单。
        fresh.child_order_id = child.id
        fresh.child_idempotency_key = None
        fresh.firing_since = None
        if fresh.retry_count < protection.MAX_PROTECTION_RETRY:
            fresh.retry_count += 1
            fresh.status = TriggerStatus.ARMED
            # A1 第 17 轮 Q1：与 `on_child_terminal` 撤/废分支同一口径（第 11 轮 G11-2）
            # ——回 armed 前按余仓夹预留。`firing` 腿不在 `reconcile_position` 的重算
            # 状态集合里，认领窗口内的部分成交/人工卖出从不缩本腿预留；不夹就带着
            # 「预留 > 余仓」回 armed，下一轮 `_evaluate_one` 取 `qty = reserved_qty
            # or qty` 恒被 `t1.unsellable` 拦住，保护静默不出单且无状态变化可查。
            # 持仓在崩溃补发段（本事务、账户 advisory 内）已取到，直接复用；持仓行
            # 不存在时不夹（那种形态的终结归属评估侧与 matcher 的 reconcile，与本头
            # child_live 扫描同口径，本分支不代为改判）。
            if position is not None:
                fresh.reserved_qty = min(
                    fresh.reserved_qty or fresh.qty, position.qty_total
                )
        else:
            fresh.status = TriggerStatus.REJECTED
        await repo.save_trigger(fresh)
        # A1 第 3 轮 P2：死子单与 `on_child_terminal` 同一收口口径——恢复本腿的
        # 同时把认领时 paused 的 OCO 兄弟腿 resume 回 armed（`resume_siblings` 只动
        # paused 腿，重复执行是 no-op，幂等）；漏这一步会让兄弟腿永久停在 paused。
        await protection.resume_siblings(repo, fresh, now=now)
        return True
