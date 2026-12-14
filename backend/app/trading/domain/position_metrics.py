"""持仓读模型：本轮建仓、当日盈亏和回本涨幅（纯计算，不改变账务）。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from app.shared.kernel.time import to_cn
from app.shared.kernel.trading_rules import Side
from app.trading.domain.models import Position, QuoteView, Trade, money


def position_metrics(
    position: Position, quote: QuoteView | None, trades: Sequence[Trade], *, today: date
) -> dict:
    """日收益=现持仓市值−昨收持仓市值+当日卖出净额−当日买入含费金额。

    日收益率分母=昨收持仓市值+当日买入含费金额；持股天数为本轮持仓自然日（首日1天）。
    回本涨幅只恢复到已付费用后的成本，不预估未来卖出费用。记录不齐时留空。
    """
    qty = 0
    opened_on = None
    opened_at = None
    complete = True
    # 本轮（建仓 → 清空）的含费现金流与已实现盈亏：摊薄成本、累计盈亏都由它推出来，
    # 与 `cost_price`（持仓加权成本）并存——后者是账务口径，前者是对客展示口径。
    round_buys = Decimal(0)
    round_sells = Decimal(0)
    avg_cost = Decimal(0)
    ordered = sorted(
        trades, key=lambda trade: (trade.traded_at is None, trade.traded_at, trade.id or 0)
    )
    for trade in ordered:
        if trade.code != position.code or trade.account_id != position.account_id:
            continue
        if trade.traded_at is None or to_cn(trade.traded_at).date() > today:
            complete = False
            continue
        if trade.side is Side.BUY:
            if qty == 0:
                opened_on = to_cn(trade.traded_at).date()
                opened_at = to_cn(trade.traded_at)
                round_buys = Decimal(0)
                round_sells = Decimal(0)
                avg_cost = Decimal(0)
            gross = trade.amount + trade.fee.total
            if qty + trade.qty > 0:
                avg_cost = (avg_cost * qty + gross) / (qty + trade.qty)
            round_buys += gross
            qty += trade.qty
        else:
            round_sells += trade.amount - trade.fee.total
            qty -= trade.qty
            if qty < 0:
                complete = False
            if qty <= 0:
                qty, opened_on, opened_at = 0, None, None
    complete = complete and qty == position.qty_total
    cost_amount = position.cost_price * position.qty_total
    valid_quote = quote is not None and quote.price > 0
    # 摊薄成本 = （本轮含费买入金额 − 本轮卖出净额）/ 剩余股数；卖出回收的现金先冲成本，
    # 所以部分止盈之后成本会下移，累计盈亏才等于「已实现 + 浮动」而不是只算浮动。
    diluted_cost = None
    total_pnl = None
    realized = None
    if complete and round_buys > 0:
        if position.qty_total > 0:
            basis = round_buys - round_sells
            diluted_cost = (basis / position.qty_total).quantize(Decimal("0.0001"))
            if valid_quote:
                total_pnl = money(position.last_price * position.qty_total - basis)
                realized = money(total_pnl - position.pnl)
        else:
            # 当日清仓行（qty_total=0）：本轮全部卖出，已实现 = 卖出净额 − 买入含费，
            # 也就是这笔持仓的累计盈亏；摊薄成本/回本涨幅对 0 股持仓没有意义。
            total_pnl = money(round_sells - round_buys)
            realized = total_pnl
    result = {
        "pnl_pct": position.pnl / cost_amount if valid_quote and cost_amount > 0 else None,
        "realized_pnl": realized,
        "diluted_cost": diluted_cost,
        "total_pnl": total_pnl,
        "total_pnl_pct": total_pnl / cost_amount
        if total_pnl is not None and cost_amount > 0
        else None,
        "daily_pnl": None,
        "daily_pnl_pct": None,
        "daily_pnl_date": quote.trade_date if quote else None,
        "daily_pnl_gap": None,
        "opened_on": opened_on if complete else None,
        "opened_at": opened_at if complete else None,
        "holding_days": (today - opened_on).days + 1 if complete and opened_on else None,
        "break_even_pct": max(
            Decimal(0),
            (diluted_cost if diluted_cost is not None else position.cost_price)
            / quote.price
            - 1,
        )
        if valid_quote and position.cost_price > 0
        else None,
    }
    if not valid_quote:
        result["daily_pnl_gap"] = "缺少有效行情"
        return result
    if not complete:
        result["daily_pnl_gap"] = "成交记录与持仓不一致，无法还原当日收益"
        return result
    day_trades = []
    for trade in ordered:
        if (
            trade.code != position.code
            or trade.account_id != position.account_id
            or trade.traded_at is None
        ):
            continue
        day = to_cn(trade.traded_at).date()
        if day > quote.trade_date:
            result["daily_pnl_gap"] = "行情早于最新成交，等待行情更新"
            return result
        if day == quote.trade_date:
            day_trades.append(trade)
    bought = sum(trade.qty for trade in day_trades if trade.side is Side.BUY)
    sold = sum(trade.qty for trade in day_trades if trade.side is Side.SELL)
    overnight = position.qty_total - bought + sold
    if overnight < 0 or (overnight > 0 and quote.prev_close <= 0):
        result["daily_pnl_gap"] = "缺少昨收持仓基准"
        return result
    buys = sum(
        (trade.amount + trade.fee.total for trade in day_trades if trade.side is Side.BUY),
        Decimal(0),
    )
    sells = sum(
        (trade.amount - trade.fee.total for trade in day_trades if trade.side is Side.SELL),
        Decimal(0),
    )
    baseline = quote.prev_close * overnight
    daily_pnl = money(quote.price * position.qty_total - baseline + sells - buys)
    denominator = baseline + buys
    result["daily_pnl"] = daily_pnl
    result["daily_pnl_pct"] = daily_pnl / denominator if denominator > 0 else None
    return result
