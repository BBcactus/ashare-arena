"""账户收口：撤在途委托 → 持仓按最新价折算成现金（item 373）。

**谁用它**：比赛里「开赛前取消报名」和「开赛后主动退赛」都要把账户里的钱还回
用户本金池，而账户里可能还有挂单冻结和持仓。归档（`ArchiveAccount`）只会退
**可用现金**，所以归当前必须先把在途委托撤掉、把持仓折成现金，否则那部分钱
就留在归档账户里再也出不来。

**为什么按最新价折算，而不是下卖单强制平仓**：

1. 强制平仓要走「下单 → 队列 → matcher 每 3 秒扫一遍」；退赛后账户已归档、
   不再解析下单，成交结果落不回去。下单本身还要过涨跌停 / 价格笼子 / 申报单位，
   停牌或一字跌停时永远成交不了——用户的钱就被困在一个已经退赛的账户里。
2. A 股 T+1：当天买入的票当天卖不掉，强制平仓会让资金卡在退不掉的仓位上。
3. 平台对「账户值多少钱」本来就有统一口径：榜单 equity 与账户快照都是
   `现金 + 最新价 × 持仓`（见 `trading/infrastructure` 的 `snapshot` 与
   `competition` 的排行榜）。回流用同一口径，玩家看到的净值与退回的钱一致。
4. 折算不计佣金 / 印花税 / 过户费：这里没有真实成交对手方，按成交收费等于
   凭空多扣一笔钱。

**缺价格就不退**：行情拿不到时退回持仓快照价 `last_price`；两者都没有（<=0）
直接抛 `contest.price_unavailable` 让调用方失败——「拿不到价格」不能当「值 0」，
否则等于把用户的持仓清零。委托与持仓都在同一个事务里处理，重试按
`dedupe_prefix` 逐票幂等。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from app.shared.kernel.errors import Conflict, DataUnavailable
from app.shared.kernel.time import now_cn, trade_date_of
from app.shared.kernel.trading_rules import Side
from app.trading.application.events import order_event
from app.trading.application.protection import cancel_account_protections
from app.trading.domain.models import (
    ZERO,
    Account,
    LedgerEntry,
    LedgerType,
    OrderStatus,
    money,
)
from app.trading.domain.ports import MarketReadPort, TradingRepository


@dataclass(frozen=True, slots=True)
class LiquidatedPosition:
    """一只票的折算明细（写事件 / 回执用）。"""

    code: str
    qty: int
    price: Decimal
    value: Decimal
    #: 价格来源：`quote` 实时行情 / `snapshot` 持仓快照价
    price_source: str

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "qty": self.qty,
            "price": str(self.price),
            "value": str(self.value),
            "price_source": self.price_source,
        }


@dataclass(frozen=True, slots=True)
class LiquidateOutcome:
    """收口结果。`cash_after` = 折算完这一账户的可用现金，也就是归档会退回去的钱。"""

    converted: Decimal
    cash_after: Decimal
    cancelled_orders: int
    #: 本次被置为 `cancelled(reason=liquidation)` 的保护腿数量（§5.7）
    cancelled_triggers: int = 0
    positions: tuple[LiquidatedPosition, ...] = ()
    gaps: tuple[str, ...] = ()


@dataclass(slots=True)
class LiquidateAccountAtMarket:
    """把一个账户的持仓按最新价折成现金，并撤掉全部在途委托（同事务）。"""

    repo: TradingRepository
    market: MarketReadPort
    #: 撤单事件 / 折算流水的说明前缀，由调用方给出业务语义（如「退赛」「结算」）
    note: str = ""
    dedupe_prefix: str = ""

    async def execute(
        self, *, account_id: UUID, now: datetime | None = None
    ) -> LiquidateOutcome | None:
        at = now or now_cn()
        account = await self.repo.get_account(account_id)
        if account is None:
            return None
        if account.archived:
            # 归档即收口完成：再跑一遍不产生任何写入（重复退赛/结算走这里）
            return LiquidateOutcome(
                converted=ZERO,
                cash_after=ZERO,
                cancelled_orders=0,
                gaps=("account.already_archived",),
            )

        # 行情在拿锁之前取：网络请求不能压在账户行锁里等
        prices, gaps = await self._prices(account_id)

        # 与撮合/下单/撤单/废单同序（roadmap #20④ 残余）：清算原本直接「账户行 →
        # 订单行」，而撮合是「advisory → 订单行 → 账户行」，两边交叉等待会 40P01。
        # 先拿同一账户的 advisory，让清算与撮合串行化；一把 xact 锁覆盖整个清算事务
        # （多张订单的累计解冻仍同事务）。拿不到按账户忙碌处理，与 place/cancel 同口径：
        # 不阻塞撮合轮次，清算调用方（退赛/结算收口）本身可重入，重试安全。
        if not await self.repo.try_lock_account(account_id):
            raise Conflict(
                "账户正在记账（撮合结算中），请稍后重试", code="account.busy"
            )

        # 锁内重读最新值（item 85 P2-2）：上面的 `get_account` 是在行情获取前做的
        # 归档预检，身份映射里留有旧对象；`get_account(for_update=True)` 会命中它并
        # 返回旧值，折算入账后整行回写会抹掉并发的成交/出入金。此处无挂起改动，
        # 用绕过身份映射的锁内重读。
        locked = await self.repo.get_account_for_update(account_id)
        if locked is None:
            return None

        # §5.7 接线表：先撤全部 trigger（含 OCO），再撤订单/平仓。
        # 反过来会让平仓后的 armed 腿再下卖单（被 insufficient_position 拒、刷 rejection 噪音）。
        cancelled_triggers = await cancel_account_protections(self.repo, account_id, now=at)

        cancelled = await self._cancel_open_orders(locked, at=at)

        converted = ZERO
        rows: list[LiquidatedPosition] = []
        for position in await self.repo.list_positions(account_id):
            price, source = self._price_of(position.code, prices, position.last_price)
            qty = position.qty_total
            value = money(price * qty)
            # 幂等键按「每笔折算」代际生成：同一 (前缀, 票) 的第二次折算——收口窗口里又买回来、
            # 或归档前失败后重试期间 agent 正常买入——必须**按增量入账**，不能命中旧键就跳过。
            # 过去命中旧键时只跳过入账、仍把 qty 清零，等于把新持仓的钱静默蒸发
            # （PR #312 评审 P1-1：同票窗口成交实测少退 6000，重试路径同样触发）。
            # 入账与清零现在绑在同一分支、同一事务里，二者不可能再分叉。
            key = f"{self.dedupe_prefix}:{position.code}"
            generation = 1
            while await self.repo.get_ledger_by_dedupe(key) is not None:
                generation += 1
                key = f"{self.dedupe_prefix}:{position.code}:g{generation}"
            locked.cash = money(locked.cash + value)
            await self.repo.add_ledger(
                LedgerEntry(
                    account_id=account_id,
                    trade_date=trade_date_of(at),
                    type=LedgerType.LIQUIDATE,
                    delta_cash=value,
                    delta_qty=-qty,
                    balance_after=locked.cash,
                    note=f"{self.note or '账户收口'}：{position.code} {qty} 股 @ {price}",
                    dedupe_key=key,
                )
            )
            converted = money(converted + value)
            # 仓位清零（qty=0 的持仓行保留，历史可查）
            position.qty_total = 0
            position.qty_available = 0
            position.frozen_qty = 0
            position.last_price = price
            await self.repo.save_position(position)
            rows.append(
                LiquidatedPosition(
                    code=position.code,
                    qty=qty,
                    price=price,
                    value=value,
                    price_source=source,
                )
            )

        locked.sync_withdrawable()
        await self.repo.save_account(locked)
        await self.repo.commit()
        return LiquidateOutcome(
            converted=converted,
            cash_after=locked.available_cash,
            cancelled_orders=cancelled,
            cancelled_triggers=len(cancelled_triggers),
            positions=tuple(rows),
            gaps=gaps,
        )

    # ------------------------------------------------------------------ 行情

    async def _prices(self, account_id: UUID) -> tuple[dict[str, Decimal], tuple[str, ...]]:
        """按持仓取最新价；行情整体不可用时返回空表（逐票退回快照价）。"""
        codes = [position.code for position in await self.repo.list_positions(account_id)]
        if not codes:
            return {}, ()
        try:
            quotes = await self.market.quotes(codes)
        except Exception:  # noqa: BLE001 - 行情失败不是致命错：逐票退回快照价
            return {}, ("quote.unavailable",)
        prices = {code: quote.price for code, quote in quotes.items() if quote.price > 0}
        gaps = tuple(f"{code}:quote.missing" for code in codes if code not in prices)
        return prices, gaps

    def _price_of(
        self, code: str, prices: dict[str, Decimal], snapshot_price: Decimal
    ) -> tuple[Decimal, str]:
        price = prices.get(code)
        if price is not None:
            return price, "quote"
        if snapshot_price > 0:
            return snapshot_price, "snapshot"
        raise DataUnavailable(
            f"持仓 {code} 没有可用价格（行情与持仓快照价都取不到），折算会把它当 0，已拒绝",
            code="contest.price_unavailable",
            detail={"code": code},
        )

    # -------------------------------------------------------------- 在途委托

    async def _cancel_open_orders(self, account: Account, *, at: datetime) -> int:
        """撤掉账户全部在途委托并解冻（冻结直接扣在传进来的账户对象上，不另读一行）。

        不撤的话账户归档后委托仍在队列里，matcher 照样能成交——钱已经退回本金池，
        成交会把 cash 打成负数。账务与 `orders.cancel_order` 同一套：买解冻资金、
        卖解冻数量。

        **分页撤到没有在途委托为止**（item 88 P1-2）：`list_orders` 默认只返回
        100 张，退赛账户挂单超过 100 张时，第 101 张起会留在队列里、归档后继续
        被撮合。每批撤完再查下一批，直到查不到 `submitted/partial`。
        """
        cancelled = 0
        while True:
            batch = await self.repo.list_orders(
                account.id,
                statuses=[OrderStatus.SUBMITTED, OrderStatus.PARTIAL],
                limit=200,
            )
            if not batch:
                break
            progressed = 0
            for order in batch:
                current = await self.repo.get_order_for_update(order.id)
                if current is None or current.status not in (
                    OrderStatus.SUBMITTED,
                    OrderStatus.PARTIAL,
                ):
                    continue
                if current.side is Side.BUY:
                    account.frozen_cash = money(
                        max(ZERO, account.frozen_cash - current.frozen_remaining())
                    )
                else:
                    position = await self.repo.get_position(
                        account.id, current.code, for_update=True
                    )
                    if position is not None:
                        position.frozen_qty = max(
                            0, position.frozen_qty - current.remaining_qty
                        )
                        await self.repo.save_position(position)
                reason = f"{self.note or '账户收口'}：撤在途委托"
                current.enter_terminal(OrderStatus.CANCELLED, at=at)
                current.reason = (
                    f"{current.reason} | {reason}" if current.reason else reason
                )
                await self.repo.save_order(current)
                event = order_event(current, as_of=at, reason=reason)
                if event is not None:
                    await self.repo.emit(event)
                cancelled += 1
                progressed += 1
            # 一批里一张都没撤成（全部已被并发撤掉/状态变化）就没有下一批可撤了
            if progressed == 0:
                break
        return cancelled


__all__ = ["LiquidateAccountAtMarket", "LiquidateOutcome", "LiquidatedPosition"]
