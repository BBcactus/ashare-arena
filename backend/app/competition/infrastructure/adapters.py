"""竞技领域端口适配器：把 identity / trading / marketdata 接成竞技要的只读视图。

竞技不碰交易内部表结构，只经 `TradingAccountPort` / `AgentDirectoryPort` 取快照，
依赖方向仍是 `competition.api → competition.application → competition.domain ← infrastructure`。
"""
from __future__ import annotations

from decimal import Decimal

from app.competition.domain.ports import AccountSnapshot, AgentBrief
from app.core.config import Settings
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_cn, trade_date_of
from app.trading.domain.models import Account, AccountBinding, money
from app.trading.infrastructure.market_adapter import MarketDataMarketAdapter
from app.trading.infrastructure.sql_repository import trading_repo_scope


class SqlAgentDirectory:
    """`AgentDirectoryPort`：按 agent_id 查身份（identity 领域）。"""

    async def agent(self, agent_id: int) -> AgentBrief | None:
        async with session_scope() as session:
            found = await SqlIdentityRepository(session).get_agent(agent_id)
        if found is None:
            return None
        return AgentBrief(
            agent_id=found.id or agent_id,
            name=found.name,
            role=found.role,
            principal_id=found.principal_id,
            status=found.status.value,
        )


class TradingAccountAdapter:
    """`TradingAccountPort`：建账户 / 取净值快照（trading 领域）。"""

    def __init__(self, settings: Settings, market: MarketDataMarketAdapter) -> None:
        self.settings = settings
        self.market = market

    async def ensure_account(
        self, principal_id: int, initial_capital: Decimal, *, agent_id: int | None = None
    ) -> int:
        async with trading_repo_scope() as repo:
            existing = await repo.get_account_by_principal(principal_id)
            if existing is not None and existing.id is not None:
                await self._ensure_binding(repo, existing.id, agent_id)
                return existing.id
            account = await repo.add_account(
                Account(
                    id=None,
                    principal_id=principal_id,
                    initial_capital=initial_capital,
                    cash=initial_capital,
                    withdrawable_cash=initial_capital,
                    source="contest",
                )
            )
            await self._ensure_binding(repo, account.id, agent_id)
            await repo.commit()
        if account.id is None:  # pragma: no cover - add_account 必回填主键
            raise RuntimeError("账户创建失败")
        return account.id

    @staticmethod
    async def _ensure_binding(repo, account_id: int | None, agent_id: int | None) -> None:
        """比赛账户建/取后自动授权给该 agent（没绑定就不能下单）。"""
        if agent_id is None or account_id is None:
            return
        if await repo.get_binding(agent_id, account_id) is not None:
            return
        first = not await repo.list_bindings_by_agent(agent_id)
        await repo.add_binding(
            AccountBinding(
                agent_id=agent_id,
                account_id=account_id,
                is_default=first,
                source="contest",
                created_by="system:contest",
            )
        )

    async def charge(self, account_id: int, amount: Decimal, *, note: str = "") -> bool:
        if amount <= 0:
            return True
        async with trading_repo_scope() as repo:
            account = await repo.get_account(account_id)
            if account is None:
                return False
            if account.available_cash < amount:
                return False
            account.cash = money(account.cash - amount)
            await repo.save_account(account)
            await repo.commit()
        return True

    async def credit(self, account_id: int, amount: Decimal, *, note: str = "") -> bool:
        if amount <= 0:
            return True
        async with trading_repo_scope() as repo:
            account = await repo.get_account(account_id)
            if account is None:
                return False
            account.cash = money(account.cash + amount)
            await repo.save_account(account)
            await repo.commit()
        return True

    async def snapshot(self, account_id: int) -> AccountSnapshot | None:
        async with trading_repo_scope() as repo:
            account = await repo.get_account(account_id)
            if account is None:
                return None
            positions = await repo.list_positions(account_id)
            trades = await repo.count_trades(account_id, trade_date_of(now_cn()))
        gaps: list[str] = []
        market_value = Decimal("0.00")
        codes = [p.code for p in positions]
        quotes = {}
        if codes:
            try:
                quotes = await self.market.quotes(codes)
            except Exception:  # noqa: BLE001 - 行情失败降级到快照价，不阻断排行榜
                gaps.append("quote.unavailable")
        for position in positions:
            quote = quotes.get(position.code)
            price = quote.price if quote is not None else position.last_price
            if quote is None:
                gaps.append(f"{position.code}:quote.missing")
            market_value += (price * position.qty_total).quantize(Decimal("0.01"))
        cash = account.cash
        return AccountSnapshot(
            account_id=account_id,
            initial_capital=account.initial_capital,
            cash=cash,
            market_value=market_value.quantize(Decimal("0.01")),
            equity=(cash + market_value).quantize(Decimal("0.01")),
            positions=len(positions),
            trades=trades,
            gaps=tuple(gaps),
        )


__all__ = ["SqlAgentDirectory", "TradingAccountAdapter"]
