"""竞技领域端口适配器：把 identity / trading / marketdata 接成竞技要的只读视图。

竞技不碰交易内部表结构，只经 `TradingAccountPort` / `AgentDirectoryPort` 取快照，
依赖方向仍是 `competition.api → competition.application → competition.domain ← infrastructure`。
"""
from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.exc import IntegrityError

from app.competition.domain.ports import AccountSnapshot, AgentBrief
from app.core.config import Settings
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict
from app.shared.kernel.time import now_cn, trade_date_of
from app.trading.application.binding import ArchiveAccount
from app.trading.application.capital import (
    AllocateCapital,
    EnsureUserCapital,
    announce_capital_change,
)
from app.trading.domain.account_rules import build_account_rules
from app.trading.domain.models import (
    ZERO,
    Account,
    AccountBinding,
    LedgerEntry,
    LedgerType,
    money,
)
from app.trading.infrastructure.market_adapter import MarketDataMarketAdapter
from app.trading.infrastructure.sql_repository import trading_repo_scope


class SqlAgentDirectory:
    """`AgentDirectoryPort`：按 agent_id 查身份（identity 领域）。"""

    async def agent(self, agent_id: UUID) -> AgentBrief | None:
        async with session_scope() as session:
            found = await SqlIdentityRepository(session).get_agent(agent_id)
        if found is None:
            return None
        return self._brief(found, agent_id)

    async def get_many(self, agent_ids: list[UUID]) -> dict[UUID, AgentBrief]:
        """一次查完榜单所有 agent，避免 N+1。"""
        ids = list(dict.fromkeys(agent_ids))
        if not ids:
            return {}
        async with session_scope() as session:
            found = await SqlIdentityRepository(session).get_agents(ids)
        return {agent_id: self._brief(agent, agent_id) for agent_id, agent in found.items()}

    @staticmethod
    def _brief(found, agent_id: UUID) -> AgentBrief:
        return AgentBrief(
            agent_id=found.id or agent_id,
            name=found.name,
            role=found.role,
            principal_id=found.principal_id,
            status=found.status.value,
        )


#: 比赛流水类型 → `trading.capital_changed` 的 kind（§5.8.2）。
#: 不在表里的 ledger_type（fee / 买卖）不发资金事件。
_CAPITAL_KIND_BY_LEDGER: dict[str, str] = {
    "contest_entry": "contest_fee",
    "contest_prize": "contest_prize",
    "contest_refund": "contest_refund",
}


class TradingAccountAdapter:
    """`TradingAccountPort`：建账户 / 取净值快照（trading 领域）。"""

    def __init__(self, settings: Settings, market: MarketDataMarketAdapter) -> None:
        self.settings = settings
        self.market = market

    async def ensure_account(
        self,
        principal_id: UUID,
        initial_capital: Decimal,
        *,
        agent_id: UUID | None = None,
        contest_id: int | None = None,
        rules_spec: Mapping[str, Any] | None = None,
    ) -> UUID:
        """比赛账户硬隔离：一场比赛一个 agent 一个账户，绝不复用个人账户。

        只有带 `contest_id + agent_id` 的调用才建比赛账户；缺归属信息时退化为
        「取 principal 现有账户」，仅为兼容旧调用，JoinContest 必须带全。
        `rules_spec` 是赛制派生规则，只在**新建**时落快照；复用已有账户不覆盖。
        """
        async with trading_repo_scope() as repo:
            if agent_id is not None and contest_id is not None:
                existing = await repo.get_contest_account(contest_id, agent_id)
                if existing is not None and existing.id is not None:
                    await self._ensure_binding(
                        repo, existing.id, agent_id, make_default=True
                    )
                    await repo.commit()
                    return existing.id
                account = await repo.add_account(
                    Account(
                        id=None,
                        principal_id=principal_id,
                        initial_capital=initial_capital,
                        cash=initial_capital,
                        # 比赛资金只在赛内流转：可提现恒 0
                        withdrawable_cash=Decimal("0.00"),
                        source="contest",
                        contest_id=contest_id,
                        owner_agent_id=agent_id,
                        rules=build_account_rules(explicit=rules_spec),
                    )
                )
                await self._ensure_binding(
                    repo, account.id, agent_id, make_default=True
                )
                await repo.commit()
                if account.id is None:  # pragma: no cover - add_account 必回填主键
                    raise RuntimeError("账户创建失败")
                return account.id

            existing = await repo.get_account_by_principal(principal_id)
            if existing is not None and existing.id is not None:
                await self._ensure_binding(repo, existing.id, agent_id)
                await repo.commit()
                return existing.id
            account = await repo.add_account(
                Account(
                    id=None,
                    principal_id=principal_id,
                    initial_capital=initial_capital,
                    cash=initial_capital,
                    withdrawable_cash=initial_capital,
                    source="contest",
                    rules=build_account_rules(explicit=rules_spec),
                )
            )
            await self._ensure_binding(repo, account.id, agent_id)
            await repo.commit()
        if account.id is None:  # pragma: no cover - add_account 必回填主键
            raise RuntimeError("账户创建失败")
        return account.id

    async def user_principal(self, agent_id: UUID) -> UUID | None:
        """agent → 归属用户 principal（owner_user_id 存的是 user_account.id）。"""
        async with trading_repo_scope() as repo:
            agent = await SqlIdentityRepository(repo.session).get_agent(agent_id)
            if agent is None:
                return None
            return await repo.resolve_user_principal(agent.principal_id)

    async def ensure_pool_funds(self, principal_id: UUID, required: Decimal) -> None:
        async with trading_repo_scope() as repo:
            pool = await EnsureUserCapital(repo).execute(principal_id)
            if pool.available_capital < required:
                raise Conflict(
                    f"本金池可用 {pool.available_capital}，不足以覆盖报名所需 "
                    f"{required}（初始资金 + 报名费）",
                    code="contest.insufficient_funds",
                    detail={
                        "available_capital": str(pool.available_capital),
                        "required": str(required),
                    },
                )
            await repo.commit()

    async def allocate_capital(
        self,
        principal_id: UUID,
        account_id: UUID,
        amount: Decimal,
        *,
        note: str = "",
        dedupe_key: str | None = None,
    ) -> None:
        async with trading_repo_scope() as repo:
            await AllocateCapital(repo).execute(
                principal_id=principal_id,
                account_id=account_id,
                amount=amount,
                note=note,
                dedupe_key=dedupe_key,
                # 比赛入金与手工分配在 agent 眼里不是一件事（§5.8.2 kind 枚举）
                capital_kind="contest_fund",
            )

    @staticmethod
    async def _ensure_binding(
        repo,
        account_id: UUID | None,
        agent_id: UUID | None,
        *,
        make_default: bool = False,
    ) -> None:
        """比赛账户建/取后自动授权给该 agent（没绑定就不能下单）。

        `make_default=True` 时把比赛账户设为该 agent 的默认账户——否则 agent 已有
        个人账户时，下单会解析到个人账户，比赛账户永远空仓。
        """
        if agent_id is None or account_id is None:
            return
        if await repo.get_binding(agent_id, account_id) is not None:
            return
        first = not await repo.list_bindings_by_agent(agent_id)
        is_default = first or make_default
        if make_default and not first:
            await repo.clear_default_binding(agent_id)
        await repo.add_binding(
            AccountBinding(
                agent_id=agent_id,
                account_id=account_id,
                is_default=is_default,
                source="contest",
                created_by="system:contest",
            )
        )

    async def charge(
        self,
        account_id: UUID,
        amount: Decimal,
        *,
        note: str = "",
        dedupe_key: str | None = None,
        ledger_type: str = "fee",
    ) -> bool:
        if amount <= 0:
            return True
        return await self._move(
            account_id,
            -amount,
            note=note,
            dedupe_key=dedupe_key,
            ledger_type=ledger_type,
        )

    async def credit(
        self,
        account_id: UUID,
        amount: Decimal,
        *,
        note: str = "",
        dedupe_key: str | None = None,
        ledger_type: str = "fee",
    ) -> bool:
        if amount <= 0:
            return True
        return await self._move(
            account_id,
            amount,
            note=note,
            dedupe_key=dedupe_key,
            ledger_type=ledger_type,
        )

    async def _move(
        self,
        account_id: UUID,
        amount: Decimal,
        *,
        note: str,
        dedupe_key: str | None,
        ledger_type: str,
    ) -> bool:
        """账户加减钱 + 落流水，同一事务；带 dedupe_key 时重放不会二次入账。"""
        async with trading_repo_scope() as repo:
            if dedupe_key and await repo.get_ledger_by_dedupe(dedupe_key) is not None:
                return True
            account = await repo.get_account(account_id, for_update=True)
            if account is None:
                return False
            if amount < 0 and account.available_cash < -amount:
                return False
            balance = money(account.cash + amount)
            account.cash = balance
            await repo.save_account(account)
            await repo.add_ledger(
                LedgerEntry(
                    account_id=account_id,
                    trade_date=trade_date_of(now_cn()),
                    type=LedgerType(ledger_type),
                    delta_cash=amount,
                    delta_qty=0,
                    balance_after=balance,
                    note=note,
                    dedupe_key=dedupe_key,
                )
            )
            # 报名费/奖金/退费的资金事件（§5.8.2）：只认比赛相关的流水类型，
            # 日常手续费不在这里发（agent 的每笔成交已有 order_filled 那条链路）。
            capital_kind = _CAPITAL_KIND_BY_LEDGER.get(ledger_type)
            if capital_kind is not None:
                await announce_capital_change(
                    repo,
                    account,
                    kind=capital_kind,
                    amount=amount,
                    reason=note,
                    by="system:contest",
                )
            try:
                await repo.commit()
            except IntegrityError:
                # 并发下两个同键请求都过了预检：后到者撞唯一索引，视为已处理。
                await repo.rollback()
                return True
        return True

    async def ensure_personal_account(self, principal_id: UUID) -> UUID:
        async with trading_repo_scope() as repo:
            existing = await repo.get_account_by_principal(principal_id)
            if existing is not None:
                return existing.id
            created = await repo.add_account(
                Account(
                    id=None,
                    principal_id=principal_id,
                    name=f"账户 #{principal_id}",
                    initial_capital=ZERO,
                    cash=ZERO,
                    frozen_cash=ZERO,
                    withdrawable_cash=ZERO,
                    source="personal",
                )
            )
            await repo.commit()
            return created.id

    async def archive_account(self, account_id: UUID) -> None:
        async with trading_repo_scope() as repo:
            await ArchiveAccount(repo).execute(account_id=account_id)

    async def snapshot(self, account_id: UUID) -> AccountSnapshot | None:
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
