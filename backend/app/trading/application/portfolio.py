"""组合查询用例：账户 / 持仓 / 委托 / 成交。

读路径不写库：持仓的 `last_price` 是撮合时落库的快照，这里用实时行情覆盖成
「浮动盈亏」，行情缺失时退回快照并把 gap 报出来（缺数据写 gap，不当 0）。
"""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

from app.core.config import Settings
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import now_cn
from app.trading.application.orders import can_access_account, resolve_account
from app.trading.domain.models import Account, Order, Position, QuoteView
from app.trading.domain.ports import MarketReadPort, TradingRepository


async def _quote_map(
    market: MarketReadPort, codes: list[str]
) -> tuple[dict[str, QuoteView], list[str]]:
    if not codes:
        return {}, []
    try:
        return await market.quotes(codes), []
    except DataUnavailable:
        quotes: dict[str, QuoteView] = {}
        for code in codes:
            try:
                quotes[code] = await market.quote(code)
            except DataUnavailable:
                continue
        return quotes, [c for c in codes if c not in quotes]


async def _positions_with_price(
    repo: TradingRepository,
    market: MarketReadPort,
    account: Account,
) -> tuple[list[dict], list[str], Decimal]:
    positions = await repo.list_positions(account.id)
    quotes, missing = await _quote_map(market, [p.code for p in positions])
    rows: list[dict] = []
    market_value = Decimal("0.00")
    gaps: list[str] = [f"{code}:quote.missing" for code in missing]
    for position in positions:
        quote = quotes.get(position.code)
        view: Position = (
            replace(position, last_price=quote.price) if quote is not None else position
        )
        market_value += view.market_value
        row = view.to_payload()
        row["name"] = quote.name if quote else None
        row["quote_as_of"] = quote.as_of if quote else None
        rows.append(row)
    return rows, gaps, Decimal(market_value).quantize(Decimal("0.01"))


def _account_payload(account: Account, market_value: Decimal) -> dict:
    payload = account.to_payload()
    payload["market_value"] = str(market_value)
    payload["equity"] = str(
        (account.cash + market_value).quantize(Decimal("0.01"))
    )
    payload["total_pnl"] = str(
        (account.cash + market_value - account.initial_capital).quantize(Decimal("0.01"))
    )
    return payload


def _order_payload(order: Order) -> dict:
    return order.to_payload()


async def get_account(
    repo: TradingRepository,
    market: MarketReadPort,
    settings: Settings,
    *,
    principal_id: int | None = None,
    agent_id: int | None = None,
    account_id: int | None = None,
) -> ToolResult:
    account = await resolve_account(
        repo, settings, principal_id, agent_id=agent_id, account_id=account_id
    )
    rows, gaps, market_value = await _positions_with_price(repo, market, account)
    fact = _account_payload(account, market_value)
    fact["positions"] = rows
    return ok(fact, evidence="资金/持仓为记账值；市值按实时行情重估", gaps=gaps, as_of=now_cn())


async def list_positions(
    repo: TradingRepository,
    market: MarketReadPort,
    settings: Settings,
    *,
    principal_id: int | None = None,
    agent_id: int | None = None,
    account_id: int | None = None,
) -> ToolResult:
    account = await resolve_account(
        repo, settings, principal_id, agent_id=agent_id, account_id=account_id
    )
    rows, gaps, _ = await _positions_with_price(repo, market, account)
    return ok(rows, evidence=f"共 {len(rows)} 只持仓", gaps=gaps, as_of=now_cn())


async def list_orders(
    repo: TradingRepository,
    settings: Settings,
    *,
    statuses: list[str] | None = None,
    limit: int = 100,
    principal_id: int | None = None,
    agent_id: int | None = None,
    account_id: int | None = None,
) -> ToolResult:
    from app.trading.domain.models import OrderStatus

    account = await resolve_account(
        repo, settings, principal_id, agent_id=agent_id, account_id=account_id
    )
    parsed = [OrderStatus(s) for s in statuses] if statuses else None
    orders = await repo.list_orders(account.id, statuses=parsed, limit=limit)
    return ok(
        [_order_payload(o) for o in orders],
        evidence=f"共 {len(orders)} 笔委托（最新在前）",
        as_of=now_cn(),
    )


async def list_trades(
    repo: TradingRepository,
    settings: Settings,
    *,
    limit: int = 100,
    principal_id: int | None = None,
    agent_id: int | None = None,
    account_id: int | None = None,
) -> ToolResult:
    account = await resolve_account(
        repo, settings, principal_id, agent_id=agent_id, account_id=account_id
    )
    trades = await repo.list_trades(account.id, limit=limit)
    return ok(
        [t.to_payload() for t in trades],
        evidence=f"共 {len(trades)} 笔成交（最新在前）",
        as_of=now_cn(),
    )


async def get_order(
    repo: TradingRepository,
    settings: Settings,
    order_id: int,
    *,
    principal_id: int | None = None,
    agent_id: int | None = None,
) -> ToolResult:
    from app.shared.kernel.errors import NotFound

    order = await repo.get_order(order_id)
    # 别人的单一律「不存在」：不暴露「单号存在但你没权限」（防枚举）
    if order is None or not await can_access_account(
        repo, order.account_id, principal_id=principal_id, agent_id=agent_id
    ):
        raise NotFound(f"委托不存在: {order_id}", code="order.not_found")
    return ok(_order_payload(order), evidence="委托状态", as_of=order.submitted_at)
