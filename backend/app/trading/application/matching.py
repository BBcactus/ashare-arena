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
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from decimal import Decimal

from app.core.config import Settings
from app.shared.infra.calendar import TradingCalendar
from app.shared.kernel.errors import DataUnavailable, DomainError
from app.shared.kernel.time import (
    is_continuous_trading,
    is_open_auction,
    now_cn,
    trade_date_of,
)
from app.shared.kernel.trading_rules import Side
from app.trading.application.events import order_event
from app.trading.domain.matching import MatchPlan, book_gap, fee_delta, plan_fills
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

logger = logging.getLogger(__name__)

RepoScope = Callable[[], AbstractAsyncContextManager[TradingRepository]]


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
        calendar: TradingCalendar | None = None,
        interval_seconds: float | None = None,
    ) -> None:
        self._repo_scope = repo_scope
        self._market = market
        self._settings = settings
        self._calendar = calendar
        self._interval = interval_seconds or settings.matcher_interval_seconds
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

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
    async def run_once(self, *, now: datetime | None = None) -> MatchSummary:
        now = now or now_cn()
        summary = MatchSummary()
        if not self._in_session(now):
            return summary

        await self._roll_t1(now)

        async with self._repo_scope() as repo:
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
            except Exception:
                logger.exception("match order %s failed", order.id)
                summary.skip(f"{order.code}:error")
        if summary.filled_trades:
            logger.info(
                "matcher: scanned=%d orders=%d trades=%d",
                summary.scanned,
                summary.filled_orders,
                summary.filled_trades,
            )
        return summary

    def _in_session(self, now: datetime) -> bool:
        if self._settings.matcher_force_session:
            return True
        if self._calendar is not None and not self._calendar.is_trading_day(
            trade_date_of(now)
        ):
            return False
        return is_continuous_trading(now) or is_open_auction(now)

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
            summary.skip(f"{order.code}:quote.missing")
            return
        if quote.prev_close <= 0:
            summary.skip(f"{order.code}:quote.no_prev_close")
            return
        if book is None:
            summary.skip(f"{order.code}:book.missing")
            return
        gap = book_gap(
            book,
            now=now,
            max_age_seconds=self._settings.matcher_book_max_age_seconds,
        )
        if gap:
            summary.skip(f"{order.code}:{gap}")
            return

        async with self._repo_scope() as repo:
            if not await repo.try_lock_account(order.account_id):
                summary.skip(f"{order.code}:account.busy")
                return
            fresh = await repo.get_order_for_update(order.id)
            if fresh is None or not fresh.status.is_open or fresh.remaining_qty <= 0:
                return
            account = await repo.get_account(order.account_id, for_update=True)
            if account is None:
                summary.skip(f"{order.code}:account.not_found")
                return
            position = await repo.get_position(
                order.account_id, order.code, for_update=True
            )
            if fresh.side is Side.SELL and position is None:
                summary.skip(f"{order.code}:risk.insufficient_position")
                return

            if fresh.side is Side.BUY:
                cash_for_order = money(account.available_cash + fresh.frozen_remaining())
                qty_for_order = fresh.remaining_qty
            else:
                assert position is not None
                cash_for_order = None
                qty_for_order = position.sellable_qty + fresh.frozen_qty

            plan = plan_fills(
                side=fresh.side,
                limit_price=fresh.price,
                remaining_qty=fresh.remaining_qty,
                book=book,
                prior_amount=fresh.filled_amount,
                cash_for_order=cash_for_order,
                qty_for_order=qty_for_order,
                limit_up=quote.limit_up,
                limit_down=quote.limit_down,
            )
            for gap_code in plan.gaps:
                summary.skip(f"{order.code}:{gap_code}")
            if not plan.fills:
                return

            await self._settle(
                repo=repo,
                order=fresh,
                account=account,
                position=position,
                plan=plan,
                now=now,
                summary=summary,
            )
            await repo.commit()

    async def _settle(
        self,
        *,
        repo: TradingRepository,
        order: Order,
        account: Account,
        position: Position | None,
        plan: MatchPlan,
        now: datetime,
        summary: MatchSummary,
    ) -> None:
        """同事务落成交：每档一笔 trade、两条流水、一次持仓变更。"""
        is_buy = order.side is Side.BUY
        if is_buy and position is None:
            position = Position(
                account_id=account.id,
                code=order.code,
                last_price=order.price,
            )
        assert position is not None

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

            account.withdrawable_cash = money(account.cash - account.frozen_cash)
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
            )
            await repo.add_trade(last_trade)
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
            order.status = OrderStatus.FILLED
            order.filled_at = now
        elif order.filled_qty > 0:
            order.status = OrderStatus.PARTIAL

        if order.filled_qty > 0:
            summary.filled_orders += 1

        await repo.save_account(account)
        await repo.save_position(position)
        await repo.save_order(order)
        # 成交事实回灌事件中枢（与成交同事务：不会出现「有成交没事件」）
        event = order_event(order, as_of=now, trade=last_trade)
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


async def roll_t1(
    repo: TradingRepository,
    calendar: TradingCalendar | None,
    *,
    now: datetime | None = None,
    force_session: bool = False,
) -> list[dict]:
    """T+1 解锁：交易日 09:15 后首次执行，按 (账户, 交易日) 幂等。

    如果当天已有买入成交却没跑过解锁，说明漏跑了——记 `t1.missed` 而不是
    中途解锁，否则当天买的股票会被放行卖出，破坏 T+1。
    """
    now = now or now_cn()
    if not force_session and (now.hour, now.minute) < (9, 15):
        return []
    today = trade_date_of(now)
    if not force_session and calendar is not None and not calendar.is_trading_day(today):
        return []

    results: list[dict] = []
    for account in await repo.list_accounts():
        if await repo.get_roll(account.id, today) is not None:
            continue
        buys = await repo.count_trades(account.id, today, side=Side.BUY)
        if buys > 0:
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
        for position in await repo.list_positions(account.id):
            if position.qty_available != position.qty_total:
                position.qty_available = position.qty_total
                await repo.save_position(position)
        await repo.add_roll(
            T1Roll(account_id=account.id, trade_date=today, status="done")
        )
        results.append({"account_id": account.id, "status": "done"})
    await repo.commit()
    if results:
        logger.info("t1 roll: %s", results)
    return results
