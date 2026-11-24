"""撮合纯函数：盘口闸门 / 价格校验 / 五档吃单。

规则唯一事实来源：`docs/trading-engine.md` §5、`docs/trading-rules-reference.md` §2–§4。
本模块不碰数据库、不读时钟（`now` 由调用方传入），因此可以精确单测。

关键口径：
- **限价是拦截线**：买单只吃价格 ≤ 限价的卖档，卖单只吃价格 ≥ 限价的买档；
- **单笔成交费按委托累计成交额计**：佣金最低 5 元是「每笔委托」而不是「每档成交」，
  分档成交时 `fee(本次) = fee(累计成交额) − fee(之前累计成交额)`，否则拆成 5 档会被
  收 5 次最低佣金，和冻结的预估费用对不上；
- **资金/可卖数量是硬约束**：买不到就不成交，形成 `risk.cash` gap，绝不透支。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from app.shared.kernel.time import trade_date_of
from app.shared.kernel.trading_rules import (
    Board,
    Fee,
    Side,
    board_of,
    calc_fee,
    round_price,
)
from app.trading.domain.models import BookView, money


@dataclass(frozen=True, slots=True)
class Cage:
    """价格笼子区间（科创/创业），`None` 表示该侧不设限。"""

    lo: Decimal | None = None
    hi: Decimal | None = None


@dataclass(frozen=True, slots=True)
class FillPlan:
    price: Decimal
    qty: int
    amount: Decimal
    fee: Fee
    level: int


@dataclass(frozen=True, slots=True)
class MatchPlan:
    fills: tuple[FillPlan, ...] = ()
    gaps: tuple[str, ...] = ()
    benchmark: Decimal | None = None
    avg_price: Decimal | None = None
    slippage: Decimal | None = None


def book_gap(book: BookView, *, now: datetime, max_age_seconds: float) -> str | None:
    """盘口闸门：没时间戳 / 不是今天 / 太旧，一律不撮（缺数据不当 0）。"""
    if book.ts is None:
        return "book.no_trade_date"
    if book.trade_date is None or book.trade_date != trade_date_of(now):
        return "book.not_today"
    if (now - book.ts).total_seconds() > max_age_seconds:
        return "book.stale"
    return None


def price_cage(
    code: str,
    *,
    side: Side,
    book: BookView,
    last_price: Decimal | None = None,
    prev_close: Decimal | None = None,
) -> Cage | None:
    """科创/创业价格笼子：买入 ≤ 基准×102%，卖出 ≥ 基准×98%；主板无笼子。

    基准价口径（docs/trading-rules-reference.md §3）：
    买 → 卖一 / 买一 / 最新价 / 昨收；卖 → 买一 / 卖一 / 最新价 / 昨收。
    """
    if board_of(code) not in (Board.GEM, Board.STAR):
        return None
    base = (
        book.ask1 or book.bid1
        if side is Side.BUY
        else book.bid1 or book.ask1
    )
    base = base or last_price or prev_close
    if not base or base <= 0:
        return None
    if side is Side.BUY:
        return Cage(hi=round_price(base * Decimal("1.02")))
    return Cage(lo=round_price(base * Decimal("0.98")))


def check_price(
    code: str,
    *,
    side: Side,
    price: Decimal,
    limit_up: Decimal | None,
    limit_down: Decimal | None,
    book: BookView,
    last_price: Decimal | None = None,
    prev_close: Decimal | None = None,
) -> list[str]:
    """涨跌停校验 + 价格笼子，返回违规 gap 列表（空 = 合法）。

    `limit_up` / `limit_down` 为 `None` 表示当日无涨跌幅（上市初期），
    此时跳过涨跌停校验；价格笼子（科创创业）照旧生效。
    """
    gaps: list[str] = []
    if (
        limit_up is not None
        and limit_down is not None
        and (price < limit_down or price > limit_up)
    ):
        gaps.append("risk.price_out_of_cage")
    cage = price_cage(
        code, side=side, book=book, last_price=last_price, prev_close=prev_close
    )
    if cage is not None:
        if cage.hi is not None and price > cage.hi:
            gaps.append("risk.price_out_of_cage")
        if cage.lo is not None and price < cage.lo:
            gaps.append("risk.price_out_of_cage")
    return gaps


def fee_delta(side: Side, prior_amount: Decimal, added_amount: Decimal) -> Fee:
    """按委托累计成交额计费，返回本次增量（最低佣金只收一次）。

    `prior_amount == 0` 表示这是本委托的第一笔成交——此时不能拿
    `calc_fee(0)`（它也会收最低 5 元）当「已付费用」，否则第一档会漏收佣金。
    """
    if prior_amount <= 0:
        return calc_fee(side, added_amount)
    before = calc_fee(side, prior_amount)
    after = calc_fee(side, prior_amount + added_amount)
    return Fee(
        commission=after.commission - before.commission,
        stamp_tax=after.stamp_tax - before.stamp_tax,
        transfer_fee=after.transfer_fee - before.transfer_fee,
        total=after.total - before.total,
    )


def _max_affordable(
    side: Side, price: Decimal, max_qty: int, cash: Decimal, prior_amount: Decimal
) -> int:
    """在 `cash` 内最多能买多少股（含费，二分；费用随成交额单调递增）。"""
    if max_qty <= 0 or cash <= 0:
        return 0

    def cost(qty: int) -> Decimal:
        amount = money(price * qty)
        return amount + fee_delta(side, prior_amount, amount).total

    lo, hi = 0, max_qty
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if cost(mid) <= cash:
            lo = mid
        else:
            hi = mid - 1
    return lo


def plan_fills(
    *,
    side: Side,
    limit_price: Decimal,
    remaining_qty: int,
    book: BookView,
    prior_amount: Decimal = Decimal(0),
    cash_for_order: Decimal | None = None,
    qty_for_order: int | None = None,
    limit_up: Decimal | None = None,
    limit_down: Decimal | None = None,
) -> MatchPlan:
    """五档吃单计划。`cash_for_order`/`qty_for_order` 是**扣除其他委托冻结后**本单可用额度。"""
    gaps: list[str] = []
    levels = book.asks if side is Side.BUY else book.bids

    if not levels:
        gaps.append("book.empty_asks" if side is Side.BUY else "book.empty_bids")
        return MatchPlan(gaps=tuple(gaps))

    # 一侧全贴涨跌停 → 真实市场是排队而不是有量可吃，记 gap 不硬撮（§2）
    if (
        side is Side.BUY
        and limit_up is not None
        and all(level.price >= limit_up for level in levels)
    ):
        gaps.append("book.limit_up")
    elif (
        side is Side.SELL
        and limit_down is not None
        and all(level.price <= limit_down for level in levels)
    ):
        gaps.append("book.limit_down")

    if side is Side.BUY:
        eligible = [level for level in levels if level.price <= limit_price]
    else:
        eligible = [level for level in levels if level.price >= limit_price]
    if not eligible:
        gaps.append("book.no_fill_in_limit")
        return MatchPlan(gaps=tuple(gaps))

    remaining = remaining_qty
    budget_cash = cash_for_order if cash_for_order is not None else Decimal(999999999999)
    budget_qty = qty_for_order if qty_for_order is not None else remaining
    filled_amount = Decimal("0.00")
    fills: list[FillPlan] = []
    cash_short = False
    qty_short = False

    for index, level in enumerate(eligible):
        if remaining <= 0:
            break
        take = min(remaining, level.qty, budget_qty)
        if take <= 0:
            qty_short = True
            break

        price = level.price
        amount = money(price * take)
        fee = fee_delta(side, prior_amount + filled_amount, amount)
        if side is Side.BUY:
            spent = sum((f.amount + f.fee.total for f in fills), Decimal("0.00"))
            affordable = _max_affordable(
                side, price, take, budget_cash - spent, prior_amount + filled_amount
            )
            if affordable <= 0:
                cash_short = True
                break
            if affordable < take:
                take = affordable
                amount = money(price * take)
                fee = fee_delta(side, prior_amount + filled_amount, amount)
                cash_short = True

        fills.append(
            FillPlan(price=price, qty=take, amount=amount, fee=fee, level=index)
        )
        filled_amount += amount
        remaining -= take
        budget_qty -= take
        if cash_short:
            break

    if not fills:
        if cash_short:
            gaps.append("risk.cash")
        elif qty_short:
            gaps.append("risk.available")
        return MatchPlan(gaps=tuple(gaps))

    # 额度先用完、委托还有剩余 → 明确告诉调用方为什么没吃完
    if remaining > 0:
        if side is Side.BUY and budget_cash <= 0:
            cash_short = True
        if budget_qty <= 0:
            qty_short = True

    total_qty = sum(f.qty for f in fills)
    total_amount = sum((f.amount for f in fills), Decimal("0.00"))
    avg_price = money(total_amount / Decimal(total_qty))
    benchmark = book.mid
    slippage = None
    if benchmark and benchmark > 0:
        raw = (avg_price - benchmark) / benchmark
        slippage = raw if side is Side.BUY else -raw
        if slippage > Decimal("0.002"):
            gaps.append("slippage")
    if cash_short and remaining > 0:
        gaps.append("risk.cash")
    if qty_short and remaining > 0:
        gaps.append("risk.available")

    return MatchPlan(
        fills=tuple(fills),
        gaps=tuple(dict.fromkeys(gaps)),
        benchmark=benchmark,
        avg_price=avg_price,
        slippage=slippage,
    )
