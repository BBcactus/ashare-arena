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
            qty += trade.qty
        else:
            qty -= trade.qty
            if qty < 0:
                complete = False
            if qty <= 0:
                qty, opened_on, opened_at = 0, None, None
    complete = complete and qty == position.qty_total
    cost_amount = position.cost_price * position.qty_total
    valid_quote = quote is not None and quote.price > 0
    result = {
        "pnl_pct": position.pnl / cost_amount if valid_quote and cost_amount > 0 else None,
        "daily_pnl": None,
        "daily_pnl_pct": None,
        "daily_pnl_date": quote.trade_date if quote else None,
        "daily_pnl_gap": None,
        "opened_on": opened_on if complete else None,
        "opened_at": opened_at if complete else None,
        "holding_days": (today - opened_on).days + 1 if complete and opened_on else None,
        "break_even_pct": max(Decimal(0), position.cost_price / quote.price - 1)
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
