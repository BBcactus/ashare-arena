"""试验预算用例的只读事实端口（SQL 实现）：账户权益、持仓标记、试验成交、归属范围。

只读：不写交易表、不动账户资金/账本。缺数据（如持仓无 last_price）显式返回
`unpriced` / `marks=None`，由领域层标 gap，不按 0 伪造。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.infrastructure.models import Agent, UserAccount
from app.strategy.infrastructure.models import PlaybookRow, PlaybookVersionRow, TrialBudgetTradeRow
from app.trading.infrastructure.models import (
    AccountEquityDaily,
    AgentAccountBinding,
    CapitalAccount,
    OmsOrder,
    OmsPosition,
)


def _f(value: Decimal | float | None) -> float | None:
    return float(value) if value is not None else None


def _allocation_payload(row: TrialBudgetTradeRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "budget_id": row.budget_id,
        "trade_id": row.trade_id,
        "order_id": row.order_id,
        "side": row.side,
        "code": row.code,
        "price": float(row.price),
        "qty": int(row.qty),
        "amount": float(row.amount),
        "fee": float(row.fee),
        "cost_basis_removed": float(row.cost_basis_removed or 0),
        "realized_pnl": float(row.realized_pnl or 0),
        "traded_at": row.traded_at,
    }


class SqlTrialBudgetFacts:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------------ 账户

    async def account_snapshot(self, account_id: UUID) -> dict[str, Any] | None:
        account = await self._session.get(CapitalAccount, account_id)
        if account is None:
            return None
        positions = (
            await self._session.execute(
                select(OmsPosition).where(
                    OmsPosition.account_id == account_id, OmsPosition.qty_total > 0
                )
            )
        ).scalars().all()
        market_value = Decimal(0)
        unpriced: list[str] = []
        for pos in positions:
            last_price = Decimal(pos.last_price or 0)
            if last_price > 0:
                market_value += (last_price * pos.qty_total).quantize(Decimal("0.01"))
            else:
                unpriced.append(pos.code)
        cash = Decimal(account.cash or 0)
        frozen = Decimal(account.frozen_cash or 0)
        market_value = market_value.quantize(Decimal("0.01"))
        return {
            "id": account.id,
            "name": account.name,
            "principal_id": account.principal_id,
            "owner_agent_id": account.owner_agent_id,
            "archived_at": account.archived_at,
            "contest_id": account.contest_id,
            "cash": float(cash),
            "frozen_cash": float(frozen),
            "available_cash": float(cash - frozen),
            "positions_market_value": float(market_value),
            "equity": float((cash + market_value).quantize(Decimal("0.01"))),
            "unpriced": unpriced,
        }

    async def marks_for_account(self, account_id: UUID) -> dict[str, float | None]:
        positions = (
            await self._session.execute(
                select(OmsPosition).where(
                    OmsPosition.account_id == account_id, OmsPosition.qty_total > 0
                )
            )
        ).scalars().all()
        marks: dict[str, float | None] = {}
        for pos in positions:
            price = Decimal(pos.last_price or 0)
            marks[pos.code] = float(price) if price > 0 else None
        return marks

    async def account_agent_ids(self, account_id: UUID) -> list[UUID]:
        account = await self._session.get(CapitalAccount, account_id)
        ids: list[UUID] = []
        if account is not None and account.owner_agent_id is not None:
            ids.append(account.owner_agent_id)
        bindings = (
            await self._session.execute(
                select(AgentAccountBinding.agent_id).where(
                    AgentAccountBinding.account_id == account_id,
                    AgentAccountBinding.revoked_at.is_(None),
                )
            )
        ).scalars().all()
        for agent_id in bindings:
            if agent_id not in ids:
                ids.append(agent_id)
        return ids

    async def account_owned_by_agent(self, account_id: UUID, agent_id: UUID) -> bool:
        account = await self._session.get(CapitalAccount, account_id)
        if account is None:
            return False
        if account.owner_agent_id == agent_id:
            return True
        binding = (
            await self._session.execute(
                select(AgentAccountBinding.id).where(
                    AgentAccountBinding.account_id == account_id,
                    AgentAccountBinding.agent_id == agent_id,
                    AgentAccountBinding.revoked_at.is_(None),
                )
            )
        ).first()
        return binding is not None

    async def account_owned_by_user(self, account_id: UUID, user_id: UUID) -> bool:
        account = await self._session.get(CapitalAccount, account_id)
        if account is None:
            return False
        user = await self._session.get(UserAccount, user_id)
        if user is not None and account.principal_id == user.principal_id:
            return True
        agents = await self._account_agent_ids_for_owner(account, user_id)
        return bool(agents)

    async def _account_agent_ids_for_owner(
        self, account: CapitalAccount, user_id: UUID
    ) -> list[UUID]:
        owned_agents = (
            await self._session.execute(
                select(Agent.id).where(
                    Agent.owner_user_id == user_id, Agent.deleted_at.is_(None)
                )
            )
        ).scalars().all()
        if not owned_agents:
            return []
        if account.owner_agent_id is not None and account.owner_agent_id in owned_agents:
            return [account.owner_agent_id]
        binding = (
            await self._session.execute(
                select(AgentAccountBinding.agent_id).where(
                    AgentAccountBinding.account_id == account.id,
                    AgentAccountBinding.agent_id.in_(owned_agents),
                    AgentAccountBinding.revoked_at.is_(None),
                )
            )
        ).scalars().all()
        return list(binding)

    async def agent_owned_by_user(self, agent_id: UUID, user_id: UUID) -> bool:
        agent = await self._session.get(Agent, agent_id)
        return agent is not None and agent.owner_user_id == user_id

    async def accessible_account_ids(
        self,
        *,
        viewer_kind: str,
        agent_id: UUID | None,
        user_id: UUID | None,
    ) -> list[UUID] | None:
        """返回可见账户 id 列表；`None` 表示管理员全量（不限制）。"""
        if viewer_kind == "admin":
            return None
        ids: list[UUID] = []
        if agent_id is not None:
            rows = (
                await self._session.execute(
                    select(CapitalAccount.id).where(
                        CapitalAccount.owner_agent_id == agent_id
                    )
                )
            ).scalars().all()
            ids.extend(rows)
            bindings = (
                await self._session.execute(
                    select(AgentAccountBinding.account_id).where(
                        AgentAccountBinding.agent_id == agent_id,
                        AgentAccountBinding.revoked_at.is_(None),
                    )
                )
            ).scalars().all()
            ids.extend(bindings)
        elif user_id is not None:
            user = await self._session.get(UserAccount, user_id)
            clauses = []
            if user is not None:
                clauses.append(CapitalAccount.principal_id == user.principal_id)
            owned_agents = (
                await self._session.execute(
                    select(Agent.id).where(
                        Agent.owner_user_id == user_id, Agent.deleted_at.is_(None)
                    )
                )
            ).scalars().all()
            if owned_agents:
                clauses.append(CapitalAccount.owner_agent_id.in_(owned_agents))
                bindings = (
                    await self._session.execute(
                        select(AgentAccountBinding.account_id).where(
                            AgentAccountBinding.agent_id.in_(owned_agents),
                            AgentAccountBinding.revoked_at.is_(None),
                        )
                    )
                ).scalars().all()
                ids.extend(bindings)
            if clauses:
                rows = (
                    await self._session.execute(
                        select(CapitalAccount.id).where(or_(*clauses))
                    )
                ).scalars().all()
                ids.extend(rows)
        # 去重保序
        seen: set[UUID] = set()
        unique: list[UUID] = []
        for account_id in ids:
            if account_id not in seen:
                seen.add(account_id)
                unique.append(account_id)
        return unique

    # ------------------------------------------------------------------ 成交/权益

    async def trial_trades(
        self, account_id: UUID, trial_budget_id: int
    ) -> list[dict[str, Any]]:
        """试验归属成交分片（`trial_budget_trade`），按成交时间升序重算指标。"""
        rows = (
            await self._session.execute(
                select(TrialBudgetTradeRow)
                .where(
                    TrialBudgetTradeRow.account_id == account_id,
                    TrialBudgetTradeRow.budget_id == trial_budget_id,
                )
                .order_by(
                    TrialBudgetTradeRow.traded_at.asc(), TrialBudgetTradeRow.id.asc()
                )
            )
        ).scalars().all()
        return [_allocation_payload(row) for row in rows]

    async def trial_allocations_for_code(
        self, account_id: UUID, code: str
    ) -> list[dict[str, Any]]:
        """账户+代码的全部试验成交归属（跨预算，按时间升序），用于归属卖单 FIFO。"""
        rows = (
            await self._session.execute(
                select(TrialBudgetTradeRow)
                .where(
                    TrialBudgetTradeRow.account_id == account_id,
                    TrialBudgetTradeRow.code == code,
                )
                .order_by(
                    TrialBudgetTradeRow.traded_at.asc(), TrialBudgetTradeRow.id.asc()
                )
            )
        ).scalars().all()
        return [_allocation_payload(row) for row in rows]

    async def trial_allocations_for_trade(
        self, trade_id: int
    ) -> list[dict[str, Any]]:
        """某笔成交已写入的归属分片（重复事件/重放幂等检查）。"""
        rows = (
            await self._session.execute(
                select(TrialBudgetTradeRow)
                .where(TrialBudgetTradeRow.trade_id == trade_id)
                .order_by(TrialBudgetTradeRow.id.asc())
            )
        ).scalars().all()
        return [_allocation_payload(row) for row in rows]

    async def trial_pending_buys(
        self, account_id: UUID, trial_budget_id: int
    ) -> list[dict[str, Any]]:
        """同预算在途未成交买单的剩余敞口（含部分成交剩余；限价×剩余数量）。"""
        rows = (
            await self._session.execute(
                select(OmsOrder)
                .where(
                    OmsOrder.account_id == account_id,
                    OmsOrder.trial_budget_id == trial_budget_id,
                    OmsOrder.side == "buy",
                    OmsOrder.status.in_(("submitted", "partial")),
                )
                .order_by(OmsOrder.id.asc())
            )
        ).scalars().all()
        out: list[dict[str, Any]] = []
        for order in rows:
            remaining = int(order.qty) - int(order.filled_qty or 0)
            if remaining <= 0 or int(order.qty) <= 0:
                continue
            price = Decimal(order.price)
            amount = (price * remaining).quantize(Decimal("0.01"))
            est_fee = Decimal(order.est_fee or 0) * Decimal(remaining) / Decimal(order.qty)
            out.append(
                {
                    "order_id": order.id,
                    "code": order.code,
                    "remaining_qty": remaining,
                    "price": float(price),
                    "remaining_amount": float(amount.quantize(Decimal("0.01"))),
                    "remaining_est_fee": float(est_fee.quantize(Decimal("0.01"))),
                }
            )
        return out

    async def equity_curve(
        self, account_id: UUID, *, limit: int = 60
    ) -> list[dict[str, Any]]:
        rows = (
            await self._session.execute(
                select(AccountEquityDaily)
                .where(AccountEquityDaily.account_id == account_id)
                .order_by(AccountEquityDaily.trade_date.desc())
                .limit(limit)
            )
        ).scalars().all()
        return [
            {
                "trade_date": row.trade_date.isoformat(),
                "equity_close": _f(row.equity_close),
                "cash_close": _f(row.cash_close),
                "net_flow": _f(row.net_flow),
            }
            for row in reversed(rows)
        ]

    # ------------------------------------------------------------------ 打法

    async def playbook_current_version(self, playbook_key: str) -> int | None:
        row = (
            await self._session.execute(
                select(PlaybookRow).where(PlaybookRow.key == playbook_key)
            )
        ).scalar_one_or_none()
        return int(row.version) if row is not None else None

    async def playbook_version_exists(self, playbook_key: str, version: int) -> bool:
        current = await self.playbook_current_version(playbook_key)
        if current == version:
            return True
        row = (
            await self._session.execute(
                select(PlaybookVersionRow.id).where(
                    and_(
                        PlaybookVersionRow.playbook_key == playbook_key,
                        PlaybookVersionRow.version == version,
                    )
                )
            )
        ).first()
        return row is not None


__all__ = ["SqlTrialBudgetFacts"]
