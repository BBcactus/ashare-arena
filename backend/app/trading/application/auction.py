"""09:25 开盘集合竞价结算（研究 S2）。

口径（docs/design/auction-matching-research.md §5.6）：

- 开盘价跟随真实市场（D3=A）：`auction_daily.auction_price` 优先；单票 live quote
  `price`（09:25–09:30 的最新价就是竞价结果）兜底；两者都拿不到就写 gap 跳过，
  **不拿平台自己的委托去算开盘价**。
- 09:15–09:25 提交、未撤、`auction_pending=True` 的委托参与；09:25–09:30 的
  「券商暂存」单（D1=B）不参与，09:30 转连续竞价。
- 买限价 ≥ 开盘价 / 卖限价 ≤ 开盘价 即可成交，统一以**开盘价**成交。
- 同价排序：价格优先 → 时间优先（`submitted_at`）→ `id`，确定性、不做比例分配（D4=A）。
- 幂等（R10）：`oms_auction_settlement` 的 `(trade_date, code)` 唯一键 + 每单成交前
  在行锁内复检 `auction_pending/status/submitted_at`；`oms_trade` 另有
  `(order_id) WHERE match_type='open_auction'` 唯一索引兜底。
- 原子与可重试：同一 code 的成交与结算台账在**一个事务里一次提交**（每单只
  flush），不会出现「trade 已落、台账行缺失」的半成品；本轮存在未收口缺口
  （账户忙 / 结算失败 / 零成交）时台账写 `status="partial"` 而非 `"settled"`，
  后续重跑（admin 触发或补跑本任务）会把该 code 的缺口委托继续按定盘价结掉，
  台账计数跨轮累计。已成交委托重跑不会二次成交（`auction_pending` 已清 + 唯一索引）。
  例外——委托若在 `settle_fills` 内被试验预算守卫（item 635）或策略执行守卫
  （item 641）终止，订单已是终态、
  退出竞价池，**不回写** `auction_pending`（R1，见 `GAP_SETTLE_TERMINATED`）：
  这是正常退场不是待重试缺口，只进台账 gap 注记、不阻断 settled。

账务全部复用 `OrderMatcher.settle_fills`：冻结解冻、费用、T+1、流水、事件与连续
竞价同一条链路，避免两套账。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from uuid import UUID

from app.core.config import Settings
from app.marketdata.domain.ports import TradingCalendarPort
from app.shared.kernel.errors import DataUnavailable, DomainError
from app.shared.kernel.time import combine_cn, now_cn, trade_date_of
from app.shared.kernel.trading_rules import Fee, Side
from app.trading.application.events import auction_settled_event
from app.trading.application.matching import (
    settle_fills,
    terminate_archived_order,
    terminate_order_for_reason,
)
from app.trading.domain.matching import FillPlan, MatchPlan
from app.trading.domain.models import (
    AuctionSettlement,
    MatchSummary,
    Order,
    OrderStatus,
    money,
)
from app.trading.domain.ports import MarketReadPort, TradingRepository
from app.trading.domain.session import order_window

logger = logging.getLogger(__name__)

#: 开盘价缺失时的 gap 文案（与 MCP `{fact,gap,evidence,as_of}` 口径一致）。
GAP_PRICE_MISSING = "auction.price_missing"
GAP_ACCOUNT_BUSY = "auction.account_busy"
GAP_SETTLE_FAILED = "auction.settle_failed"
#: `settle_fills` 被调用却没有产生成交（如账户现金并发异常不足）：委托必须留在
#: 竞价池等重试，不能按「已结算」收口——按缺口计入，台账写 `partial`。
GAP_SETTLE_NO_FILL = "auction.settle_no_fill"
#: `settle_fills` 内部被试验预算守卫（item 635：`allow_trial_fill` →
#: `cancel_open_buy_orders(prefer_order=同一对象)` → `enter_terminal(CANCELLED)`，
#: R1）或策略执行守卫（item 641，同型路径）终止。订单已终态退出竞价池，
#: **不是**可重试缺口：不得回写 `auction_pending`
#: （终态行不在 `clear_auction_pending` 清理范围，回写即永久污染索引与回执），
#: 台账记入 gap 文案供回执如实反映，但不阻断 settled。
GAP_SETTLE_TERMINATED = "auction.settle_terminated"
GAP_TOO_EARLY = "auction.too_early"
GAP_OUTSIDE_WINDOW = "auction.outside_window"
GAP_DISABLED = "auction.settle_disabled"
GAP_NOT_TRADING_DAY = "auction.not_trading_day"

#: `_settle_order` 的四态结果：成交 / 正常跳过（非缺口）/ 未收口缺口（阻断 settled）
#: / 结算内被守卫终止（终态退场，记 gap 但不阻断 settled，R1）。
_OUTCOME_FILLED = "filled"
_OUTCOME_SKIP = "skip"
_OUTCOME_BLOCK = "block"
_OUTCOME_TERMINATED = "terminated"


@dataclass(slots=True)
class AuctionSettleSummary:
    """一次结算的可观测结果（日志 / admin 任务返回）。"""

    trade_date: date
    prices: dict[str, dict] = field(default_factory=dict)
    gaps: list[str] = field(default_factory=list)
    filled_orders: int = 0
    filled_qty: int = 0
    skipped: int = 0

    def to_payload(self) -> dict:
        return {
            "trade_date": self.trade_date.isoformat(),
            "prices": self.prices,
            "gaps": list(self.gaps),
            "filled_orders": self.filled_orders,
            "filled_qty": self.filled_qty,
            "skipped": self.skipped,
        }


def _merge_settle_summary(target: AuctionSettleSummary, batch: AuctionSettleSummary) -> None:
    """把**已提交**的批次计数合并进对外汇总（A1 第 4 轮 P2-C）。

    只在批次事务 `commit()` 成功后调用：整批回滚时这批零落库，计数与 gap 都不该
    出现在返回值里（`execute` 的 except 分支会补一条 `{code}:batch` gap）。
    """
    target.filled_orders += batch.filled_orders
    target.filled_qty += batch.filled_qty
    target.skipped += batch.skipped
    target.gaps.extend(batch.gaps)
    target.prices.update(batch.prices)


class SettleOpenAuction:
    """09:25:10 日任务：把竞价池里的委托按开盘价一次性撮合。"""

    def __init__(
        self,
        repo: TradingRepository,
        market: MarketReadPort,
        settings: Settings,
        *,
        calendar: TradingCalendarPort | None = None,
    ) -> None:
        self._repo = repo
        self._market = market
        self._settings = settings
        self._calendar = calendar

    async def execute(self, now: datetime | None = None) -> AuctionSettleSummary:
        now = now or now_cn()
        today = trade_date_of(now)
        summary = AuctionSettleSummary(trade_date=today)

        if not self._settings.auction_settle_enabled:
            summary.gaps.append(GAP_DISABLED)
            return summary
        if not order_window(now).opening_auction:
            summary.gaps.append(GAP_OUTSIDE_WINDOW)
            return summary

        auction_end = combine_cn(today, time(9, 25))
        if now < auction_end:
            summary.gaps.append(GAP_TOO_EARLY)
            return summary

        if self._calendar is not None:
            calendar = await self._calendar.get_calendar()
            if not calendar.is_trading_day(today):
                summary.gaps.append(GAP_NOT_TRADING_DAY)
                return summary

        since = combine_cn(today, time.min)
        pending = await self._repo.list_auction_pending_orders(
            since=since, before=auction_end
        )
        if not pending:
            return summary

        by_code: dict[str, list[Order]] = {}
        for order in pending:
            by_code.setdefault(order.code, []).append(order)

        for code in sorted(by_code):
            try:
                await self._settle_code(
                    code=code,
                    orders=by_code[code],
                    today=today,
                    auction_end=auction_end,
                    now=now,
                    summary=summary,
                )
            except Exception:  # 按 code 隔离：整批回滚不等于整轮失败
                # 该 code 的成交与台账同事务，异常 = 整批零落库（不留「trade 已落、
                # 台账缺失」的半成品），回滚释放账户 advisory，台账保持上一轮状态
                # （partial/gap 或不存在），重跑可继续结这个 code。
                await self._repo.rollback()
                summary.gaps.append(f"{code}:{GAP_SETTLE_FAILED}:batch")
                logger.exception("open auction settle rolled back code=%s", code)
        if summary.filled_orders or summary.gaps:
            logger.info(
                "open auction settled: date=%s filled_orders=%s filled_qty=%s gaps=%s",
                today,
                summary.filled_orders,
                summary.filled_qty,
                summary.gaps,
            )
        return summary

    # ------------------------------------------------------------------ 单票
    async def _settle_code(
        self,
        *,
        code: str,
        orders: list[Order],
        today: date,
        auction_end: datetime,
        now: datetime,
        summary: AuctionSettleSummary,
    ) -> None:
        # A1 第 4 轮 P2-C：本 code 的计数与 gap 先写进批次暂存 `batch`，只有批次
        # 事务 commit 成功才合并进对外 `summary`。成交与台账同事务、按 code 整批
        # 回滚（`execute` 的 `except Exception` 只补 gap、不回滚计数），所以 commit
        # 之前累加会让返回汇总报出「零落库的一批成交」——假报告。
        batch = AuctionSettleSummary(trade_date=today)
        existing = await self._repo.get_auction_settlement(today, code)
        if existing is not None and existing.status == "settled":
            # 已无缺口收口：不重复成交（R10）。余额由订单复检与唯一索引兜底。
            return
        # 重试轮（上一轮 status=partial/gap）：台账按 code 累计上一轮的成交计数。
        # 已成交的委托 `auction_pending` 已清、不在本轮 pending 列表里，不会重复计数。
        prev_orders = existing.filled_orders if existing is not None else 0
        prev_qty = existing.filled_qty if existing is not None else 0

        price, source, auction_volume, auction_amount = await self._resolve_open_price(
            code, today, now
        )
        account_ids = sorted({order.account_id for order in orders}, key=str)
        if price is None:
            batch.gaps.append(f"{code}:{GAP_PRICE_MISSING}")
            await self._record(
                AuctionSettlement(
                    trade_date=today,
                    code=code,
                    auction_price=None,
                    status="gap",
                    source="",
                    # 上一轮已真实成交的部分不能被本轮的 gap 行清零（台账与 trade 对齐）。
                    filled_orders=prev_orders,
                    filled_qty=prev_qty,
                    gap=GAP_PRICE_MISSING,
                )
            )
            await self._emit_settled(
                account_ids=account_ids,
                trade_date=today,
                code=code,
                open_price=None,
                auction_volume=None,
                auction_amount=None,
                status="gap",
                filled_by_account={},
                cum_orders=prev_orders,
                cum_qty=prev_qty,
                gaps=[GAP_PRICE_MISSING],
                source="",
                as_of=auction_end,
            )
            await self._repo.commit()
            _merge_settle_summary(summary, batch)
            return

        batch.prices[code] = {"price": str(price), "source": source}
        eligible = [
            order
            for order in orders
            if order.status is OrderStatus.SUBMITTED
            or order.status is OrderStatus.PARTIAL
        ]
        eligible.sort(key=_auction_sort_key)

        filled_orders = 0
        filled_qty = 0
        filled_by_account: dict[UUID, tuple[int, int]] = {}
        blocker_reasons: set[str] = set()
        note_reasons: set[str] = set()
        for order in eligible:
            if not _crosses(order.side, order.price, price):
                # 未过开盘价：保持 open，09:30 由 matcher 清 pending 后转连续竞价。
                batch.skipped += 1
                continue
            qty = self._fill_qty(order.remaining_qty)
            if qty <= 0:
                batch.skipped += 1
                continue
            outcome, reason = await self._settle_order(
                order=order,
                price=price,
                qty=qty,
                auction_end=auction_end,
                now=now,
                summary=batch,
            )
            if outcome == _OUTCOME_FILLED:
                filled_orders += 1
                filled_qty += qty
                done_orders, done_qty = filled_by_account.get(order.account_id, (0, 0))
                filled_by_account[order.account_id] = (
                    done_orders + 1,
                    done_qty + qty,
                )
            elif outcome == _OUTCOME_BLOCK:
                blocker_reasons.add(reason or GAP_SETTLE_FAILED)
            elif outcome == _OUTCOME_TERMINATED:
                # R1：结算内被守卫终止的单已是终态，不产生待重试缺口，只留台账注记。
                note_reasons.add(reason or GAP_SETTLE_TERMINATED)
            # 成交与台账同事务：每单只 flush（让后续订单的列读看到本单写入），
            # 批次末尾一次 commit。

        # settled 只授予「本轮没有待重试缺口」的批次：账户忙/结算失败/零成交会把
        # 该 code 留在 partial，重跑（同一任务补跑或后台触发）继续结剩余委托；
        # 已成交委托因 pending 标记已清 + `oms_trade` 唯一索引不会二次成交。
        # 守卫终止注记（settle_terminated）如实进 gap 文案，但不阻断 settled。
        status = "settled" if not blocker_reasons else "partial"
        cum_orders = prev_orders + filled_orders
        cum_qty = prev_qty + filled_qty
        # 计数写进批次暂存，`commit()` 成功后才合并进 `summary`（见函数头注释）。
        batch.filled_orders = filled_orders
        batch.filled_qty = filled_qty
        await self._record(
            AuctionSettlement(
                trade_date=today,
                code=code,
                auction_price=price,
                status=status,
                source=source,
                filled_orders=cum_orders,
                filled_qty=cum_qty,
                gap=";".join(sorted(blocker_reasons | note_reasons)),
            )
        )
        await self._emit_settled(
            account_ids=account_ids,
            trade_date=today,
            code=code,
            open_price=price,
            auction_volume=auction_volume,
            auction_amount=auction_amount,
            status=status,
            filled_by_account=filled_by_account,
            cum_orders=cum_orders,
            cum_qty=cum_qty,
            gaps=[
                gap.split(":", 1)[1]
                for gap in batch.gaps
                if gap.startswith(f"{code}:")
            ],
            source=source,
            as_of=auction_end,
        )
        await self._repo.commit()
        _merge_settle_summary(summary, batch)

    async def _emit_settled(
        self,
        *,
        account_ids: list[UUID],
        trade_date: date,
        code: str,
        open_price: Decimal | None,
        auction_volume: int | None,
        auction_amount: Decimal | None,
        status: str,
        filled_by_account: dict[UUID, tuple[int, int]],
        cum_orders: int,
        cum_qty: int,
        gaps: list[str],
        source: str,
        as_of: datetime,
    ) -> None:
        """按账户发 `trading.auction_settled`：只叫醒在这只票上挂了竞价单的人。

        `status` 三态：`settled` 已无待重试缺口收口 / `partial` 本轮有未收口缺口、
        重跑会继续结 / `gap` 开盘价缺失。事件按
        `(date, code, account, status, settle_revision)` 去重：`settle_revision`
        是回执内容摘要（R2），累计计数、gap 集合或账户结果真的变化才会换版本
        重新叫醒；内容零变化的重跑（partial 原地踏步、重复触发）仍被去重。
        """
        for account_id in account_ids:
            filled_orders, filled_qty = filled_by_account.get(account_id, (0, 0))
            await self._repo.emit(
                auction_settled_event(
                    account_id=account_id,
                    trade_date=trade_date,
                    code=code,
                    open_price=open_price,
                    auction_volume=auction_volume,
                    auction_amount=auction_amount,
                    status=status,
                    filled_orders=filled_orders,
                    filled_qty=filled_qty,
                    cum_orders=cum_orders,
                    cum_qty=cum_qty,
                    gaps=gaps,
                    source=source,
                    as_of=as_of,
                )
            )

    async def _settle_order(
        self,
        *,
        order: Order,
        price: Decimal,
        qty: int,
        auction_end: datetime,
        now: datetime,
        summary: AuctionSettleSummary,
    ) -> tuple[str, str]:
        """结算一张竞价委托，返回 `(_OUTCOME_*, gap 原因码)`。

        **不 commit**：本单的一切写入（成交/解冻/作废）留在所属 code 的批次事务里，
        只 `flush()` 让后续订单的列读（`get_account_for_update` /
        `get_position_for_update`）看到本单已写的值；批次末尾由 `_settle_code`
        连同台账一次提交——成交与 code 级结算行原子，异常整批回滚。
        领域异常同样冒到批次边界（不在这里吞半截状态）。
        """
        # 09:25:10 与本轮 matcher / 用户撤单可能并发；锁账户后逐单复检。
        for attempt in range(3):
            if await self._repo.try_lock_account(order.account_id):
                break
            if attempt == 2:
                summary.gaps.append(f"{order.code}:{GAP_ACCOUNT_BUSY}:{order.id}")
                return _OUTCOME_BLOCK, GAP_ACCOUNT_BUSY
            await asyncio.sleep(0.2)

        assert order.id is not None
        fresh = await self._repo.get_order_for_update(order.id)
        if (
            fresh is None
            or not fresh.auction_pending
            or fresh.status is not OrderStatus.SUBMITTED
            and fresh.status is not OrderStatus.PARTIAL
            or fresh.submitted_at is None
            or fresh.submitted_at >= auction_end
            or fresh.remaining_qty <= 0
        ):
            # 并发撤/成已改变订单状态：正常退场，不算未收口缺口。本分支零写入，
            # 批次事务里不能 rollback（会连带回滚本 code 已结算的委托）。
            summary.skipped += 1
            return _OUTCOME_SKIP, ""
        # 锁内重读账户（评审二轮 P2）：`SettleOpenAuction` 一码一事务、单与单之间
        # 只 flush，`get_account(for_update=True)` 会命中身份映射里上一单留下的旧
        # 对象，第二单按旧 cash 整行回写会抹掉 flush 前会话内的累计口径差。此处
        # 无挂起改动，用列读绕过身份映射。
        account = await self._repo.get_account_for_update(fresh.account_id)
        if account is None:
            summary.gaps.append(f"{fresh.code}:account.not_found:{fresh.id}")
            return _OUTCOME_BLOCK, "account.not_found"
        if account.archived:
            # 归档账户不参与任何撮合（PR #292 对抗评审 P2-1）：归档闸门正常会
            # 挡住「有在途委托的账户」，这里兜底两类可达路径——闸门上线前的
            # 历史残留，以及「闸门通过 → 并发落竞价单 → 归档提交」的竞态。
            # 与 matcher 同一套账务：解冻 → cancelled → 事件，不产生成交；
            # 终态转换（含退出竞价池）统一由 `terminate_archived_order` →
            # `Order.enter_terminal` 收口，这里不再单独清 `auction_pending`。
            await terminate_archived_order(
                self._repo,
                fresh,
                account,
                now=now,
                summary=MatchSummary(),
                protection_enabled=self._settings.protection_enabled,
            )
            await self._repo.flush()
            summary.skipped += 1
            return _OUTCOME_SKIP, ""
        # 停用/软删 agent 的竞价单也不能成交（PR #344 评审 F4 的同一道闸）：
        # 09:25 结算是独立成交路径，不经过 matcher，只在 `_apply` 加过滤会漏掉
        # 竞价单。与归档账户同一套账务：解冻 → cancelled → 事件。
        agent_block = (
            await self._repo.agent_access_block_reason(fresh.agent_id)
            if fresh.agent_id is not None
            else None
        )
        if agent_block is not None:
            await terminate_order_for_reason(
                self._repo,
                fresh,
                account,
                now=now,
                summary=MatchSummary(),
                reason=(
                    "agent 已停用，委托作废"
                    if agent_block == "agent.disabled"
                    else "agent 已删除，委托作废"
                ),
                skip_code=agent_block,
                protection_enabled=self._settings.protection_enabled,
            )
            await self._repo.flush()
            summary.skipped += 1
            return _OUTCOME_SKIP, ""
        # 锁内重读持仓（列读绕过身份映射）：`SettleOpenAuction` 一码一事务、单与
        # 单之间 flush，同一票的第二张卖单若命中上一单留下的旧 `Position` 对象，
        # 会按旧 `frozen_qty/qty_total` 整行回写，冲掉并发变化（roadmap #20②，
        # PR #322 评审 C1）。
        position = await self._repo.get_position_for_update(
            fresh.account_id, fresh.code
        )
        amount = money(price * qty)
        plan = MatchPlan(
            fills=(
                FillPlan(
                    price=price,
                    qty=qty,
                    amount=amount,
                    # settle_fills 会按累计成交额重算增量费用，这里只是占位。
                    fee=Fee(
                        commission=Decimal("0.00"),
                        stamp_tax=Decimal("0.00"),
                        transfer_fee=Decimal("0.00"),
                        total=Decimal("0.00"),
                    ),
                    level=0,
                ),
            ),
            benchmark=price,
            avg_price=price,
        )
        match_summary = MatchSummary()
        # 先清 pending 再落账：settle_fills 内部 save_order 会把标记一并写回，
        # 避免「已成交但仍是 auction_pending」导致 matcher 再跳过它。
        before_filled = fresh.filled_qty
        fresh.auction_pending = False
        await settle_fills(
            repo=self._repo,
            order=fresh,
            account=account,
            position=position,
            plan=plan,
            quote=None,
            now=now,
            summary=match_summary,
            protection_enabled=self._settings.protection_enabled,
            match_type="open_auction",
        )
        if fresh.filled_qty == before_filled:
            if not fresh.status.is_open:
                # R1：零成交不是「卡在池里等重试」，而是 `settle_fills` 内试验预算
                # 守卫（item 635）或策略执行守卫（item 641）已把本单终止
                # （`cancel_open_buy_orders` 复用同一领域对象，
                # `enter_terminal` 已按不变式清掉 `auction_pending`）。此时绝不能把
                # pending 写回——终态行不在 `clear_auction_pending` 的清理范围，回写
                # 就是永久污染（cancelled 却留在竞价池索引）。记终止原因、不阻断
                # settled：单子已退出竞价池，没有需要重跑收口的东西。
                summary.gaps.append(
                    f"{order.code}:{GAP_SETTLE_TERMINATED}:{order.id}:{fresh.reason}"
                )
                await self._repo.flush()
                return _OUTCOME_TERMINATED, GAP_SETTLE_TERMINATED
            # `settle_fills` 一单未结（如账户现金并发异常不足按 `risk.cash` 跳过）：
            # 清 pending 标记必须撤回——订单留在竞价池、本 code 记缺口写 `partial`，
            # 重跑还能按定盘价补结；成交与清标记只在「真产生 fill」时同时成立。
            fresh.auction_pending = True
            await self._repo.save_order(fresh)
            summary.gaps.append(f"{order.code}:{GAP_SETTLE_NO_FILL}:{order.id}")
            await self._repo.flush()
            return _OUTCOME_BLOCK, GAP_SETTLE_NO_FILL
        await self._repo.flush()
        return _OUTCOME_FILLED, ""

    # ------------------------------------------------------------------ 开盘价
    async def _resolve_open_price(
        self, code: str, today: date, now: datetime
    ) -> tuple[Decimal | None, str, int | None, Decimal | None]:
        """开盘价 + 竞价量额：auction_daily → live quote → (None, "", None, None)。

        量额只来自 `auction_daily`；live quote 兜底时 `Quote.volume/amount` 是
        采集时点的累计值，09:25–09:30 恰好等于竞价量额，但它的口径依赖采集时刻，
        所以这里只取价格、不把 quote 的累计量冒充当票竞价量额。
        """
        daily = await self._repo.get_auction_snapshot(today, code)
        if daily is not None:
            return daily.price, "auction_daily", daily.volume, daily.amount

        try:
            quote = await self._market.auction_quote(code)
        except (DataUnavailable, DomainError):
            return None, "", None, None
        if quote.price <= 0:
            return None, "", None, None
        age = (now - quote.as_of).total_seconds()
        if age > self._settings.auction_quote_max_age_seconds:
            return None, "", None, None
        return quote.price, "quote", None, None

    def _fill_qty(self, remaining: int) -> int:
        rate = self._settings.auction_participation_rate
        if rate <= 0 or rate >= 1:
            return remaining
        lots = int(Decimal(remaining) * Decimal(str(rate)) // 100)
        return lots * 100

    async def _record(self, settlement: AuctionSettlement) -> None:
        await self._repo.upsert_auction_settlement(settlement)


def _crosses(side: Side, limit_price: Decimal, open_price: Decimal) -> bool:
    if side is Side.BUY:
        return limit_price >= open_price
    return limit_price <= open_price


def _auction_sort_key(order: Order) -> tuple[int, Decimal, datetime, int]:
    """价格优先 → 时间优先 → id。

    买盘价格从高到低、卖盘从低到高；`submitted_at` 缺失的排最后（正常不会发生）。
    """
    price_key = -order.price if order.side is Side.BUY else order.price
    submitted = order.submitted_at or datetime.max.replace(
        tzinfo=now_cn().tzinfo
    )
    return (0 if order.side is Side.BUY else 1, price_key, submitted, order.id or 0)


__all__ = [
    "GAP_ACCOUNT_BUSY",
    "GAP_DISABLED",
    "GAP_NOT_TRADING_DAY",
    "GAP_OUTSIDE_WINDOW",
    "GAP_PRICE_MISSING",
    "GAP_SETTLE_FAILED",
    "GAP_SETTLE_NO_FILL",
    "GAP_SETTLE_TERMINATED",
    "GAP_TOO_EARLY",
    "AuctionSettleSummary",
    "SettleOpenAuction",
]
