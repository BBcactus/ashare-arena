"""交易日志的自动事实源（只读）：订单 / 成交 / 持仓 / 日线 / 账户绑定。

口径（`docs/trade-journal.md` §一）：真实成交价、数量、费用、已实现/浮动盈亏
**一律从这里读**，agent 不能在日志里手填覆盖；缺数据返回 None 并在上层显式标
`unknown`（不当 0）。本模块只读不写交易域的 OMS 表，行程链路不受影响——即使
这里什么都没查到，日志记录本身仍然成功（`actual.status="unknown"`）。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.infrastructure.models import Agent
from app.marketdata.infrastructure.models import KlineDaily
from app.trading.infrastructure.models import (
    AgentAccountBinding,
    CapitalAccount,
    OmsOrder,
    OmsPosition,
    OmsTrade,
)


def _f(value: Any, digits: int = 4) -> float | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return round(float(value), digits)
    if isinstance(value, int | float):
        return round(float(value), digits)
    return None


class SqlJournalFacts:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def agent_owner(self, agent_id: UUID) -> dict[str, Any] | None:
        row = (
            await self._session.execute(
                select(Agent.id, Agent.owner_user_id, Agent.status).where(Agent.id == agent_id)
            )
        ).first()
        if row is None:
            return None
        return {
            "agent_id": row.id,
            "owner_user_id": row.owner_user_id,
            "status": row.status,
        }

    async def account_owned_by_agent(self, account_id: UUID, agent_id: UUID) -> bool:
        binding = await self._session.scalar(
            select(AgentAccountBinding.id).where(
                AgentAccountBinding.account_id == account_id,
                AgentAccountBinding.agent_id == agent_id,
                AgentAccountBinding.revoked_at.is_(None),
            )
        )
        if binding is not None:
            return True
        owner = await self._session.scalar(
            select(CapitalAccount.owner_agent_id).where(CapitalAccount.id == account_id)
        )
        return owner == agent_id

    async def default_account_id(self, agent_id: UUID) -> UUID | None:
        return await self._session.scalar(
            select(AgentAccountBinding.account_id)
            .where(
                AgentAccountBinding.agent_id == agent_id,
                AgentAccountBinding.revoked_at.is_(None),
            )
            .order_by(AgentAccountBinding.is_default.desc(), AgentAccountBinding.created_at.desc())
            .limit(1)
        )

    async def order(self, order_id: int) -> dict[str, Any] | None:
        row = await self._session.scalar(select(OmsOrder).where(OmsOrder.id == order_id))
        if row is None:
            return None
        return {
            "id": row.id,
            "account_id": row.account_id,
            "agent_id": row.agent_id,
            "code": row.code,
            "side": row.side,
            "price": _f(row.price),
            "qty": row.qty,
            "filled_qty": row.filled_qty,
            "filled_amount": _f(row.filled_amount, 2),
            "est_fee": _f(row.est_fee, 2),
            "status": row.status,
            "submitted_at": row.submitted_at,
            "filled_at": row.filled_at,
            "cancelled_at": row.cancelled_at,
            "expired_at": row.expired_at,
        }

    async def trades_for_order(self, order_id: int) -> list[dict[str, Any]]:
        rows = (
            (
                await self._session.execute(
                    select(OmsTrade)
                    .where(OmsTrade.order_id == order_id)
                    .order_by(OmsTrade.traded_at, OmsTrade.id)
                )
            )
            .scalars()
            .all()
        )
        return [
            {
                "id": row.id,
                "order_id": row.order_id,
                "code": row.code,
                "side": row.side,
                "price": _f(row.price),
                "qty": row.qty,
                "amount": _f(row.amount, 2),
                "fee": _f(row.fee, 2),
                "traded_at": row.traded_at,
            }
            for row in rows
        ]

    async def account_trades(self, account_id: UUID, code: str) -> list[dict[str, Any]]:
        rows = (
            (
                await self._session.execute(
                    select(OmsTrade)
                    .where(OmsTrade.account_id == account_id, OmsTrade.code == code)
                    .order_by(OmsTrade.traded_at, OmsTrade.id)
                )
            )
            .scalars()
            .all()
        )
        return [
            {
                "id": row.id,
                "code": row.code,
                "side": row.side,
                "price": _f(row.price),
                "qty": row.qty,
                "amount": _f(row.amount, 2),
                "fee": _f(row.fee, 2),
                "traded_at": row.traded_at,
            }
            for row in rows
        ]

    async def position(self, account_id: UUID, code: str) -> dict[str, Any] | None:
        row = await self._session.scalar(
            select(OmsPosition).where(
                OmsPosition.account_id == account_id, OmsPosition.code == code
            )
        )
        if row is None:
            return None
        return {
            "account_id": row.account_id,
            "code": row.code,
            "qty_total": row.qty_total,
            "qty_available": row.qty_available,
            "frozen_qty": row.frozen_qty,
            "cost_price": _f(row.cost_price),
            "last_price": _f(row.last_price),
            "updated_at": row.updated_at,
        }

    async def bars(self, code: str, *, from_date: date, limit: int = 120) -> list[dict[str, Any]]:
        rows = (
            await self._session.execute(
                select(
                    KlineDaily.trade_date,
                    KlineDaily.open,
                    KlineDaily.high,
                    KlineDaily.low,
                    KlineDaily.close,
                    KlineDaily.adj_open,
                    KlineDaily.adj_high,
                    KlineDaily.adj_low,
                    KlineDaily.adj_close,
                )
                .where(KlineDaily.code == code, KlineDaily.trade_date >= from_date)
                .order_by(KlineDaily.trade_date)
                .limit(limit)
            )
        ).all()
        return [
            {
                "trade_date": row.trade_date,
                "open": _f(row.open),
                "high": _f(row.high),
                "low": _f(row.low),
                "close": _f(row.close),
                "adj_open": _f(row.adj_open),
                "adj_high": _f(row.adj_high),
                "adj_low": _f(row.adj_low),
                "adj_close": _f(row.adj_close),
            }
            for row in rows
        ]

    async def latest_bar(self, code: str) -> dict[str, Any] | None:
        rows = (
            await self._session.execute(
                select(KlineDaily.trade_date, KlineDaily.close)
                .where(KlineDaily.code == code)
                .order_by(KlineDaily.trade_date.desc())
                .limit(1)
            )
        ).first()
        if rows is None:
            return None
        return {"trade_date": rows.trade_date, "close": _f(rows.close)}

    async def find_order_near(
        self,
        *,
        agent_id: UUID,
        code: str,
        side: str,
        around: datetime,
        window_minutes: int = 60,
        account_id: UUID | None = None,
    ) -> int | None:
        when = around if around.tzinfo is not None else around.replace(tzinfo=UTC)
        stmt = select(OmsOrder.id, OmsOrder.submitted_at).where(
            OmsOrder.agent_id == agent_id,
            OmsOrder.code == code,
            OmsOrder.side == side,
            OmsOrder.submitted_at >= when - timedelta(minutes=window_minutes),
            OmsOrder.submitted_at <= when + timedelta(minutes=window_minutes),
        )
        if account_id is not None:
            stmt = stmt.where(OmsOrder.account_id == account_id)
        rows = (await self._session.execute(stmt)).all()
        if not rows:
            return None
        best = min(
            rows,
            key=lambda r: (
                abs((r.submitted_at - when).total_seconds())
                if r.submitted_at.tzinfo is not None
                else abs((r.submitted_at.replace(tzinfo=UTC) - when).total_seconds())
            ),
        )
        return int(best.id)


__all__ = ["SqlJournalFacts"]
