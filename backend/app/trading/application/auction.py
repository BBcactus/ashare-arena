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
GAP_TOO_EARLY = "auction.too_early"
GAP_OUTSIDE_WINDOW = "auction.outside_window"
GAP_DISABLED = "auction.settle_disabled"
GAP_NOT_TRADING_DAY = "auction.not_trading_day"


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
            await self._settle_code(
                code=code,
                orders=by_code[code],
                today=today,
                auction_end=auction_end,
                now=now,
                summary=summary,
            )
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
        settled = await self._repo.get_auction_settlement(today, code)
        if settled is not None and settled.status == "settled":
            # 已结算过：不重复成交（R10）。余额由订单复检与唯一索引兜底。
            return

        price, source, auction_volume, auction_amount = await self._resolve_open_price(
            code, today, now
        )
        account_ids = sorted({order.account_id for order in orders}, key=str)
        if price is None:
            summary.gaps.append(f"{code}:{GAP_PRICE_MISSING}")
            await self._record(
                AuctionSettlement(
                    trade_date=today,
                    code=code,
                    auction_price=None,
                    status="gap",
                    source="",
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
                gaps=[GAP_PRICE_MISSING],
                source="",
                as_of=auction_end,
            )
            await self._repo.commit()
            return

        summary.prices[code] = {"price": str(price), "source": source}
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
        for order in eligible:
            if not _crosses(order.side, order.price, price):
                # 未过开盘价：保持 open，09:30 由 matcher 清 pending 后转连续竞价。
                summary.skipped += 1
                continue
            qty = self._fill_qty(order.remaining_qty)
            if qty <= 0:
                summary.skipped += 1
                continue
            result = await self._settle_order(
                order=order,
                price=price,
                qty=qty,
                auction_end=auction_end,
                now=now,
                summary=summary,
            )
            if result:
                filled_orders += 1
                filled_qty += qty
                done_orders, done_qty = filled_by_account.get(order.account_id, (0, 0))
                filled_by_account[order.account_id] = (
                    done_orders + 1,
                    done_qty + qty,
                )

        summary.filled_orders += filled_orders
        summary.filled_qty += filled_qty
        await self._record(
            AuctionSettlement(
                trade_date=today,
                code=code,
                auction_price=price,
                status="settled",
                source=source,
                filled_orders=filled_orders,
                filled_qty=filled_qty,
            )
        )
        await self._emit_settled(
            account_ids=account_ids,
            trade_date=today,
            code=code,
            open_price=price,
            auction_volume=auction_volume,
            auction_amount=auction_amount,
            status="settled",
            filled_by_account=filled_by_account,
            gaps=[
                gap.split(":", 1)[1]
                for gap in summary.gaps
                if gap.startswith(f"{code}:")
            ],
            source=source,
            as_of=auction_end,
        )
        await self._repo.commit()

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
        gaps: list[str],
        source: str,
        as_of: datetime,
    ) -> None:
        """按账户发 `trading.auction_settled`：只叫醒在这只票上挂了竞价单的人。"""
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
    ) -> bool:
        # 09:25:10 与本轮 matcher / 用户撤单可能并发；锁账户后逐单复检。
        for attempt in range(3):
            if await self._repo.try_lock_account(order.account_id):
                break
            if attempt == 2:
                summary.gaps.append(f"{order.code}:{GAP_ACCOUNT_BUSY}:{order.id}")
                return False
            await asyncio.sleep(0.2)

        assert order.id is not None
        try:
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
                summary.skipped += 1
                await self._repo.rollback()
                return False
            # 锁内重读账户（评审二轮 P2）：`SettleOpenAuction` 全程一个会话、每单
            # commit（`expire_on_commit=False`），`get_account(for_update=True)` 会命中
            # 身份映射里上一单留下的旧对象，第二单按旧 cash 整行回写会抹掉期间提交的
            # 入金/撤单解冻。此处无挂起改动，用列读绕过身份映射。
            account = await self._repo.get_account_for_update(fresh.account_id)
            if account is None:
                summary.gaps.append(f"{fresh.code}:account.not_found:{fresh.id}")
                await self._repo.rollback()
                return False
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
                )
                await self._repo.commit()
                summary.skipped += 1
                return False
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
                )
                await self._repo.commit()
                summary.skipped += 1
                return False
            # 锁内重读持仓（列读绕过身份映射）：`SettleOpenAuction` 全程一个会话、
            # 每单 commit，同一票的第二张卖单若命中上一单留下的旧 `Position` 对象，
            # 会按旧 `frozen_qty/qty_total` 整行回写，冲掉两单之间并发提交的持仓变化
            # （roadmap #20②，PR #322 评审 C1）。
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
            await self._repo.commit()
            return True
        except (DomainError, DataUnavailable) as exc:
            await self._repo.rollback()
            summary.gaps.append(f"{order.code}:{GAP_SETTLE_FAILED}:{order.id}:{exc}")
            logger.warning("auction settle failed order_id=%s: %s", order.id, exc)
            return False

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
    "GAP_TOO_EARLY",
    "AuctionSettleSummary",
    "SettleOpenAuction",
]
