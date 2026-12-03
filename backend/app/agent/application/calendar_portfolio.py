"""日历选中日的账户收益与持仓，历史数值只使用历史事实。"""

from datetime import date
from decimal import Decimal
from uuid import UUID

from app.agent.domain.ports import CalendarPortfolioPort
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import now_cn, to_cn, trade_date_of


class GetCalendarPortfolio:
    def __init__(self, port: CalendarPortfolioPort):
        self.port = port

    async def execute(self, agent_ids: list[UUID], *, day: date) -> dict:
        if day > trade_date_of(now_cn()):
            raise InvalidArgument("未来日期还没有收益和持仓记录")
        return await self.port.portfolio_for_day(agent_ids, day)


def replay_holdings(trades) -> tuple[dict, list[str]]:
    """按成交顺序重放数量和含费移动加权成本，与撮合入账口径一致。"""
    positions: dict = {}
    gaps: list[str] = []
    for trade in trades:
        key = (trade.account_id, trade.code)
        qty, cost = positions.get(key, (0, Decimal(0)))
        if trade.side == "buy":
            next_qty = qty + trade.qty
            cost = ((cost * qty + trade.amount + trade.fee) / next_qty).quantize(Decimal("0.0001"))
            qty = next_qty
        else:
            qty -= trade.qty
            if qty < 0:
                gaps.append(f"{trade.code}:成交记录不足，无法完整还原持仓")
            if qty <= 0:
                cost = Decimal(0)
        positions[key] = (qty, cost)
    return positions, list(dict.fromkeys(gaps))


def day_trade_summary(trades, day: date) -> dict:
    """展示选中日的买卖，包括收盘前已清仓的股票；卖出盈亏扣除买卖费用。"""
    holdings = {}
    groups = {}
    invalid_basis = set()
    for trade in trades:
        trade_day = to_cn(trade.traded_at).date()
        if trade_day > day:
            continue
        key = (trade.account_id, trade.code)
        qty, cost = holdings.get(key, (0, Decimal(0)))
        realized = None
        sold_cost = None
        if trade.side == "buy":
            total = qty + trade.qty
            cost = ((cost * qty + trade.amount + trade.fee) / total).quantize(Decimal("0.0001"))
            qty = total
        else:
            if qty < trade.qty:
                invalid_basis.add(key)
            if key not in invalid_basis:
                sold_cost = cost * trade.qty
                realized = trade.amount - trade.fee - sold_cost
            qty -= trade.qty
            if qty <= 0:
                qty, cost = 0, Decimal(0)
        holdings[key] = qty, cost
        if trade_day != day:
            continue
        group_key = (trade.account_id, trade.code, trade.side)
        group = groups.setdefault(
            group_key,
            {
                "code": trade.code,
                "side": trade.side,
                "qty": 0,
                "amount": Decimal(0),
                "fee": Decimal(0),
                "realized_pnl": Decimal(0),
                "cost_amount": Decimal(0),
                "basis_missing": False,
            },
        )
        group["qty"] += trade.qty
        group["amount"] += trade.amount
        group["fee"] += trade.fee
        if trade.side == "sell":
            if realized is None:
                group["basis_missing"] = True
            else:
                group["realized_pnl"] += realized
                group["cost_amount"] += sold_cost
    by_account = {}
    for (account_id, _, _), group in groups.items():
        sold = group["side"] == "sell" and not group["basis_missing"]
        row = {key: group[key] for key in ("code", "side", "qty")}
        row.update(
            {
                "price": str((group["amount"] / group["qty"]).quantize(Decimal("0.01"))),
                "amount": str(group["amount"]),
                "fee": str(group["fee"]),
                "cost_amount": str(group["cost_amount"].quantize(Decimal("0.01")))
                if sold
                else None,
                "realized_pnl": str(group["realized_pnl"].quantize(Decimal("0.01")))
                if sold
                else None,
                "realized_pct": float(group["realized_pnl"] / group["cost_amount"])
                if sold and group["cost_amount"] > 0
                else None,
            }
        )
        by_account.setdefault(account_id, []).append(row)
    return by_account
