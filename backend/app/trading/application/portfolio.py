"""组合查询用例：账户 / 持仓 / 委托 / 成交。

读路径不写库：持仓的 `last_price` 是撮合时落库的快照，这里用实时行情覆盖成
「浮动盈亏」，行情缺失时退回快照并把 gap 报出来（缺数据写 gap，不当 0）。
"""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from uuid import UUID

from app.core.config import Settings
from app.shared.kernel.errors import DataUnavailable, NotFound
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import now_cn, to_cn
from app.shared.kernel.trading_rules import Side
from app.trading.application.orders import (
    audit_cross_agent_read,
    can_read_account,
    default_account_for_agent,
    resolve_account,
    resolve_read_account,
)
from app.trading.application.protection import trigger_payload
from app.trading.domain.models import Account, Order, Position, QuoteView, Trade, money
from app.trading.domain.ports import MarketReadPort, TradingRepository
from app.trading.domain.position_metrics import position_metrics
from app.trading.domain.scope import READ_SCOPE_OWNER, ReadScope
from app.trading.domain.trigger import OrderTrigger, TriggerStatus


async def _quote_map(
    market: MarketReadPort, codes: list[str]
) -> tuple[dict[str, QuoteView], list[str]]:
    if not codes:
        return {}, []
    try:
        quotes = await market.quotes(codes)
        return quotes, [code for code in codes if code not in quotes]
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
    *,
    details: bool = False,
) -> tuple[list[dict], list[str], Decimal]:
    positions = await repo.list_positions(account.id)
    quotes, missing = await _quote_map(market, [p.code for p in positions])
    rows: list[dict] = []
    market_value = Decimal("0.00")
    gaps: list[str] = [f"{code}:quote.missing" for code in missing]
    history = await repo.list_position_trades(account.id, [p.code for p in positions]) if details and positions else []
    trades_by_code: dict[str, list] = {}
    for trade in history:
        trades_by_code.setdefault(trade.code, []).append(trade)
    today = now_cn().date()
    for position in positions:
        quote = quotes.get(position.code)
        view: Position = (
            replace(position, last_price=quote.price) if quote is not None else position
        )
        market_value += view.market_value
        row = view.to_payload()
        row["name"] = quote.name if quote else None
        row["quote_as_of"] = quote.as_of if quote else None
        if details:
            row.update(position_metrics(view, quote, trades_by_code.get(position.code, []), today=today))
        rows.append(row)
    if details:
        complete_prices = all(quotes.get(position.code) is not None for position in positions)
        equity = account.cash + market_value
        for row in rows:
            row["position_pct"] = Decimal(row["market_value"]) / equity if complete_prices and equity > 0 else None
    return rows, gaps, Decimal(market_value).quantize(Decimal("0.01"))


async def _closed_positions_with_price(
    repo: TradingRepository, market: MarketReadPort, account: Account
) -> tuple[list[dict], list[str]]:
    """当日清仓行（已卖光的持仓）：与在持仓同一套指标，供前端单独成表。"""
    loader = getattr(repo, "list_closed_positions", None)
    if loader is None:  # 只实现读持仓的仓储替身（单测）不提供清仓行
        return [], []
    today = now_cn().date()
    closed = await loader(account.id, today)
    if not closed:
        return [], []
    codes = [position.code for position in closed]
    quotes, missing = await _quote_map(market, codes)
    history = await repo.list_position_trades(account.id, codes)
    trades_by_code: dict[str, list[Trade]] = {}
    for trade in history:
        trades_by_code.setdefault(trade.code, []).append(trade)
    rows: list[dict] = []
    for position in closed:
        quote = quotes.get(position.code)
        view = replace(position, last_price=quote.price) if quote is not None else position
        row = view.to_payload()
        row["name"] = quote.name if quote else None
        row["quote_as_of"] = quote.as_of if quote else None
        row.update(
            position_metrics(view, quote, trades_by_code.get(position.code, []), today=today)
        )
        sold_today = [
            trade
            for trade in trades_by_code.get(position.code, [])
            if trade.traded_at is not None
            and to_cn(trade.traded_at).date() == today
            and trade.side is Side.SELL
        ]
        qty = sum(trade.qty for trade in sold_today)
        net = sum((trade.amount - trade.fee.total for trade in sold_today), Decimal(0))
        row["closed_qty"] = qty
        row["closed_net_amount"] = money(net)
        row["closed_avg_price"] = money(net / qty) if qty else None
        row["closed_at"] = max((trade.traded_at for trade in sold_today), default=None)
        rows.append(row)
    return rows, [f"{code}:quote.missing" for code in missing]


def _account_payload(account: Account, market_value: Decimal) -> dict:
    payload = account.to_payload()
    # item 159：每条账户类响应都回显「在哪个户上」，agent 不用靠记忆猜自己动的是哪笔钱。
    payload["account_name"] = account.name
    payload["market_value"] = str(market_value)
    payload["equity"] = str(
        (account.cash + market_value).quantize(Decimal("0.01"))
    )
    payload["total_pnl"] = str(
        (account.cash + market_value - account.initial_capital).quantize(Decimal("0.01"))
    )
    return payload


async def effective_playbook_fields(
    repo: TradingRepository, account: Account, *, agent_id: UUID | None = None
) -> dict[str, object]:
    """账户生效打法与来源：`account` = 账户自设；`agent_fallback` = 跟随 agent 主打法。

    账户和 agent 都没有可解析的主打法时三者均为 None（用户端据此显示「未设置打法」）。
    账户自己设的打法被删时仍报 `account`，key 为 None：来源是「账户的配置」，
    与下单闸门 fail-closed（悬空不回落 agent）同一事实，只是不在读路径抛错。
    """
    if account.playbook_id is not None:
        return {
            "playbook_id": account.playbook_id,
            "playbook_key": await repo.playbook_key_by_id(account.playbook_id),
            "playbook_source": "account",
        }
    agent_key = await repo.agent_playbook_key(agent_id) if agent_id is not None else None
    if agent_key is None:
        return {"playbook_id": None, "playbook_key": None, "playbook_source": None}
    return {
        "playbook_id": None,
        "playbook_key": agent_key,
        "playbook_source": "agent_fallback",
    }


def _account_key(account: Account) -> UUID:
    """已落库账户的主键；未落库（内存构造）按「账户不存在」处理，避免把 None 传进仓储。"""
    if account.id is None:
        raise NotFound("账户不存在", code="account.not_found")
    return account.id


def _account_echo(account: Account) -> dict:
    """账户维度的最小回显：账户 id / 名称 / 来源（personal|contest）/ 比赛 id / 交易规则。"""
    return {
        "account_id": account.id,
        "account_name": account.name,
        "source": account.source,
        "contest_id": account.contest_id,
        "rules": account.rules.to_payload(),
    }


def _order_payload(order: Order) -> dict:
    return order.to_payload()


#: 还占着持仓的保护状态（pending_fill 只是「等父单成交」，不算已保护）。
_PROTECTED_STATUSES = (
    TriggerStatus.ARMED,
    TriggerStatus.PAUSED,
    TriggerStatus.FIRING,
    TriggerStatus.CHILD_LIVE,
)


def _protection_by_code(
    triggers: list[OrderTrigger],
) -> dict[str, tuple[int, list[dict]]]:
    """按代码归并保护单：`protected_qty` 按组去重（OCO 两腿共享预留，不能相加）。"""
    grouped: dict[object, list[OrderTrigger]] = {}
    for trigger in triggers:
        key = trigger.oco_group if trigger.oco_group is not None else f"single:{trigger.id}"
        grouped.setdefault(key, []).append(trigger)
    by_code: dict[str, tuple[int, list[dict]]] = {}
    for legs in grouped.values():
        code = legs[0].code
        reserved = max((t.reserved_qty for t in legs), default=0)
        accumulated, payloads = by_code.setdefault(code, (0, []))
        protected = reserved if any(t.status in _PROTECTED_STATUSES for t in legs) else 0
        by_code[code] = (
            accumulated + protected,
            [*payloads, *(trigger_payload(t) for t in legs)],
        )
    return by_code


async def list_accounts(
    repo: TradingRepository,
    market: MarketReadPort,
    settings: Settings,
    *,
    principal_id: UUID | None = None,
    agent_id: UUID | None = None,
    scope: ReadScope = "self",
    owner_user_id: UUID | None = None,
    tool: str = "",
) -> ToolResult:
    """该 agent **全部未撤销绑定**的账户（多账户维度，item 159）。

    别人的账户**压根不出现**（不是 403，是查不到）；`source` 区分 personal / contest，
    比赛户带 `contest_id`。`is_default` 标出「不传 `account_id` 时命中的那个户」
    （只可能是个人户，见 `orders.resolve_account`）；没有个人户时所有项都是
    `is_default=false`，agent 每笔委托前先看它、并显式传 `account_id`。

    `scope=owner` 时列出**同一个 `owner_user_id` 名下所有 agent** 的账户（S6 跨 agent
    只读），并对读到的他人账户落 `account.cross_agent_read` 审计。
    """
    if agent_id is None:
        # 无 agent 身份（命令行/ dev 兜底）：只有一个 principal 账户，口径同 resolve_account。
        default = await resolve_account(repo, settings, principal_id)
        accounts = [default]
    else:
        if scope == READ_SCOPE_OWNER and owner_user_id is not None:
            owner_scope = True
            bindings = await repo.list_bindings_by_owner(owner_user_id)
        else:
            owner_scope = False
            bindings = await repo.list_bindings_by_agent(agent_id)
        if not bindings:
            # 空列表会被 agent 当成「没有资金」，这里明确说「没绑户」（口径同 resolve_account）。
            raise NotFound("agent 尚未绑定任何证券账户，请先在「我的」页授权账户", code="account.not_bound")
        # 不能用 resolve_account 求默认户：没有个人户时它会按设计报 account.required，
        # 而列表接口恰恰要列出全部比赛户让 agent 自己选。
        default = await default_account_for_agent(repo, agent_id)
        own_account_ids = (
            {b.account_id for b in bindings if b.agent_id == agent_id} if owner_scope else set()
        )
        accounts = []
        seen_account_ids: set[UUID] = set()
        for binding in bindings:
            # 共用账户在 owner 范围里有多条绑定，列表只出现一次。
            if binding.account_id in seen_account_ids:
                continue
            seen_account_ids.add(binding.account_id)
            account = await repo.get_account(binding.account_id)
            if account is None:
                continue
            accounts.append(account)
            if owner_scope and binding.account_id not in own_account_ids:
                await audit_cross_agent_read(
                    repo,
                    reader_agent_id=agent_id,
                    target_agent_id=binding.agent_id,
                    account_id=binding.account_id,
                    tool=tool,
                )
    items: list[dict] = []
    gaps: list[str] = []
    for account in accounts:
        rows, account_gaps, market_value = await _positions_with_price(repo, market, account)
        gaps.extend(f"#{account.id} {gap}" for gap in account_gaps)
        items.append(
            {
                "account_id": account.id,
                "name": account.name,
                "source": account.source,
                "contest_id": account.contest_id,
                "cash": str(account.cash),
                "equity": str((account.cash + market_value).quantize(Decimal("0.01"))),
                "position_count": len(rows),
                "is_default": default is not None and account.id == default.id,
                "rules": account.rules.to_payload(),
                **(await effective_playbook_fields(repo, account, agent_id=agent_id)),
            }
        )
    return ok(
        {"items": items, "count": len(items)},
        evidence=(
            "账户为该 agent 全部未撤销绑定；equity=现金+市值（实时行情重估）；"
            "is_default=不传 account_id 时命中的账户（只可能是个人户；比赛户永不自动兜底，"
            "没有个人户时全部为 false，操作哪个户都要显式传 account_id）；"
            "rules=该账户的交易规则（mandate 四档 / 可买板块 / 打法白名单 / 禁买）"
        ),
        gaps=gaps,
        as_of=now_cn(),
    )


async def _read_account(
    repo: TradingRepository,
    settings: Settings,
    *,
    account: Account | None = None,
    principal_id: UUID | None = None,
    agent_id: UUID | None = None,
    account_id: UUID | None = None,
    scope: ReadScope = "self",
    owner_user_id: UUID | None = None,
    tool: str = "",
) -> Account:
    """读路径的目标账户：调用方已按后台权限定好账户时直接用它，否则走常规身份解析。

    `account` 只给 admin 后台这类「服务端已校验过归属」的只读入口用（见
    `trading/api/admin_account_routes.py`）；agent / 用户侧仍必须走
    `resolve_read_account`，不能靠外部传入账户绕过绑定校验。
    """
    if account is not None:
        return account
    return await resolve_read_account(
        repo,
        settings,
        principal_id,
        agent_id=agent_id,
        account_id=account_id,
        scope=scope,
        owner_user_id=owner_user_id,
        tool=tool,
    )


async def get_account(
    repo: TradingRepository,
    market: MarketReadPort,
    settings: Settings,
    *,
    account: Account | None = None,
    principal_id: UUID | None = None,
    agent_id: UUID | None = None,
    account_id: UUID | None = None,
    scope: ReadScope = "self",
    owner_user_id: UUID | None = None,
    tool: str = "",
) -> ToolResult:
    account = await _read_account(
        repo,
        settings,
        account=account,
        principal_id=principal_id,
        agent_id=agent_id,
        account_id=account_id,
        scope=scope,
        owner_user_id=owner_user_id,
        tool=tool,
    )
    rows, gaps, market_value = await _positions_with_price(repo, market, account)
    fact = _account_payload(account, market_value)
    fact.update(await effective_playbook_fields(repo, account, agent_id=agent_id))
    fact["positions"] = rows
    return ok(fact, evidence="资金/持仓为记账值；市值按实时行情重估", gaps=gaps, as_of=now_cn())


async def list_positions(
    repo: TradingRepository,
    market: MarketReadPort,
    settings: Settings,
    *,
    account: Account | None = None,
    principal_id: UUID | None = None,
    agent_id: UUID | None = None,
    account_id: UUID | None = None,
    scope: ReadScope = "self",
    owner_user_id: UUID | None = None,
    tool: str = "",
) -> ToolResult:
    account = await _read_account(
        repo,
        settings,
        account=account,
        principal_id=principal_id,
        agent_id=agent_id,
        account_id=account_id,
        scope=scope,
        owner_user_id=owner_user_id,
        tool=tool,
    )
    rows, gaps, _ = await _positions_with_price(repo, market, account, details=True)
    closed_rows, closed_gaps = await _closed_positions_with_price(repo, market, account)
    triggers = await repo.list_triggers_by_account(
        _account_key(account),
        statuses=[
            TriggerStatus.PENDING_FILL,
            TriggerStatus.ARMED,
            TriggerStatus.PAUSED,
            TriggerStatus.FIRING,
            TriggerStatus.CHILD_LIVE,
        ],
        limit=200,
    )
    protection = _protection_by_code(triggers)
    for row in rows:
        protected, payloads = protection.get(str(row.get("code")), (0, []))
        total = int(row.get("qty_total") or 0)
        row["protected_qty"] = protected
        row["unprotected_qty"] = max(0, total - protected)
        row["protection"] = payloads
    return ok(
        {
            **_account_echo(account),
            "items": rows,
            "count": len(rows),
            "closed_items": closed_rows,
            "closed_count": len(closed_rows),
        },
        evidence=(
            f"共 {len(rows)} 只持仓"
            + (f"；今日清仓 {len(closed_rows)} 只（已计入当日盈亏）" if closed_rows else "")
        ),
        gaps=[*gaps, *closed_gaps],
        as_of=now_cn(),
    )


async def list_triggers(
    repo: TradingRepository,
    settings: Settings,
    *,
    statuses: list[str] | None = None,
    limit: int = 100,
    account: Account | None = None,
    principal_id: UUID | None = None,
    agent_id: UUID | None = None,
    account_id: UUID | None = None,
    scope: ReadScope = "self",
    owner_user_id: UUID | None = None,
    tool: str = "",
) -> ToolResult:
    """服务端保护单查询（`order_query(kind="triggers")` 的读侧）。"""
    account = await _read_account(
        repo,
        settings,
        account=account,
        principal_id=principal_id,
        agent_id=agent_id,
        account_id=account_id,
        scope=scope,
        owner_user_id=owner_user_id,
        tool=tool,
    )
    parsed = [TriggerStatus(s) for s in statuses] if statuses else None
    triggers = await repo.list_triggers_by_account(
        _account_key(account), statuses=parsed, limit=limit
    )
    return ok(
        {
            **_account_echo(account),
            "items": [trigger_payload(t) for t in triggers],
            "count": len(triggers),
        },
        evidence=f"共 {len(triggers)} 条触发单（最新在前）",
        as_of=now_cn(),
    )


async def get_trigger(
    repo: TradingRepository,
    settings: Settings,
    trigger_id: int,
    *,
    principal_id: UUID | None = None,
    agent_id: UUID | None = None,
    account_id: UUID | None = None,
    scope: ReadScope = "self",
    owner_user_id: UUID | None = None,
    tool: str = "",
) -> ToolResult:
    trigger = await repo.get_trigger(trigger_id)
    if trigger is None or not await can_read_account(
        repo,
        trigger.account_id,
        principal_id=principal_id,
        agent_id=agent_id,
        scope=scope,
        owner_user_id=owner_user_id,
        tool=tool,
    ):
        raise NotFound(f"触发单不存在: {trigger_id}", code="trigger.not_found")
    if account_id is not None and trigger.account_id != account_id:
        raise NotFound(f"触发单不存在: {trigger_id}", code="trigger.not_found")
    account = await repo.get_account(trigger.account_id)
    if account is None:
        raise NotFound(f"触发单不存在: {trigger_id}", code="trigger.not_found")
    return ok(
        {**_account_echo(account), **trigger_payload(trigger)},
        evidence="触发单状态",
        as_of=trigger.updated_at or trigger.created_at,
    )


async def list_orders(
    repo: TradingRepository,
    settings: Settings,
    *,
    account: Account | None = None,
    statuses: list[str] | None = None,
    limit: int = 100,
    principal_id: UUID | None = None,
    agent_id: UUID | None = None,
    account_id: UUID | None = None,
    scope: ReadScope = "self",
    owner_user_id: UUID | None = None,
    tool: str = "",
) -> ToolResult:
    from app.trading.domain.models import OrderStatus

    account = await _read_account(
        repo,
        settings,
        account=account,
        principal_id=principal_id,
        agent_id=agent_id,
        account_id=account_id,
        scope=scope,
        owner_user_id=owner_user_id,
        tool=tool,
    )
    parsed = [OrderStatus(s) for s in statuses] if statuses else None
    orders = await repo.list_orders(account.id, statuses=parsed, limit=limit)
    return ok(
        {
            **_account_echo(account),
            "items": [_order_payload(o) for o in orders],
            "count": len(orders),
        },
        evidence=f"共 {len(orders)} 笔委托（最新在前）",
        as_of=now_cn(),
    )


async def list_trades(
    repo: TradingRepository,
    settings: Settings,
    *,
    account: Account | None = None,
    limit: int = 100,
    principal_id: UUID | None = None,
    agent_id: UUID | None = None,
    account_id: UUID | None = None,
    scope: ReadScope = "self",
    owner_user_id: UUID | None = None,
    tool: str = "",
) -> ToolResult:
    account = await _read_account(
        repo,
        settings,
        account=account,
        principal_id=principal_id,
        agent_id=agent_id,
        account_id=account_id,
        scope=scope,
        owner_user_id=owner_user_id,
        tool=tool,
    )
    trades = await repo.list_trades(account.id, limit=limit)
    return ok(
        {
            **_account_echo(account),
            "items": [t.to_payload() for t in trades],
            "count": len(trades),
        },
        evidence=f"共 {len(trades)} 笔成交（最新在前）",
        as_of=now_cn(),
    )


async def get_order(
    repo: TradingRepository,
    settings: Settings,
    order_id: int,
    *,
    principal_id: UUID | None = None,
    agent_id: UUID | None = None,
    account_id: UUID | None = None,
    scope: ReadScope = "self",
    owner_user_id: UUID | None = None,
    tool: str = "",
) -> ToolResult:
    order = await repo.get_order(order_id)
    # 别人的单一律「不存在」：不暴露「单号存在但你没权限」（防枚举）
    if order is None or not await can_read_account(
        repo,
        order.account_id,
        principal_id=principal_id,
        agent_id=agent_id,
        scope=scope,
        owner_user_id=owner_user_id,
        tool=tool,
    ):
        raise NotFound(f"委托不存在: {order_id}", code="order.not_found")
    # 传了 account_id 就是「我在这个户上查这笔单」：单子不在这户也一律「不存在」，
    # 与 cancel_order 的归属口径一致（否则 agent 会以为单子在 A 户、实际在 B 户）。
    if account_id is not None and order.account_id != account_id:
        raise NotFound(f"委托不存在: {order_id}", code="order.not_found")
    account = await repo.get_account(order.account_id)
    if account is None:
        raise NotFound(f"委托不存在: {order_id}", code="order.not_found")
    return ok(
        {**_account_echo(account), **_order_payload(order)},
        evidence="委托状态",
        as_of=order.submitted_at,
    )
