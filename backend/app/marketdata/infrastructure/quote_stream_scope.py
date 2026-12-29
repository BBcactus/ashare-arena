"""Agent 行情流重点范围（M2）：持仓 ∪ 在途委托 ∪ 未过期自选，只读 `table()` 投影。

跨域只读用 `table()` + 裸列名，不 import 其他领域的 ORM（根 CLAUDE.md §1.1 / backend
CLAUDE.md）。只返回本 agent 的代码集合：摘要与 `scope=agent` 不泄露其他 agent 的范围。
"""
from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import column, or_, select, table, union
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketdata.domain.quote_stream_subscription import (
    StreamSubscriptionRegistryPort,
)
from app.shared.kernel.time import to_cn

_ACCOUNT = table(
    "capital_account",
    column("id"),
    column("owner_agent_id"),
    column("archived_at"),
)
_BINDING = table(
    "agent_account_binding",
    column("agent_id"),
    column("account_id"),
    column("revoked_at"),
)
_POSITION = table(
    "oms_position",
    column("account_id"),
    column("code"),
    column("qty_total"),
)
_ORDER = table(
    "oms_order",
    column("account_id"),
    column("code"),
    column("status"),
)
_WATCH = table(
    "watch_item",
    column("agent_id"),
    column("code"),
    column("expires_at"),
)

#: 在途委托状态（与 `OrderStatus.is_open` 一致：submitted/partial）。
_OPEN_ORDER_STATUSES = ("submitted", "partial")


def _account_scope(agent_id: UUID):
    owned = (
        select(_ACCOUNT.c.id)
        .where(_ACCOUNT.c.owner_agent_id == agent_id)
        .where(_ACCOUNT.c.archived_at.is_(None))
    )
    bound = (
        select(_BINDING.c.account_id)
        .where(_BINDING.c.agent_id == agent_id)
        .where(_BINDING.c.revoked_at.is_(None))
    )
    return union(owned, bound)


class SqlAgentStreamScope:
    """`AgentFocusScopePort` 的 PostgreSQL 实现。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def focus_codes(self, agent_id: UUID, now: datetime) -> list[str]:
        moment = to_cn(now)
        accounts = _account_scope(agent_id)
        positions = await self._session.execute(
            select(_POSITION.c.code)
            .where(_POSITION.c.account_id.in_(accounts))
            .where(_POSITION.c.qty_total > 0)
            .distinct()
        )
        orders = await self._session.execute(
            select(_ORDER.c.code)
            .where(_ORDER.c.account_id.in_(accounts))
            .where(_ORDER.c.status.in_(_OPEN_ORDER_STATUSES))
            .distinct()
        )
        watch = await self._session.execute(
            select(_WATCH.c.code)
            .where(_WATCH.c.agent_id == agent_id)
            .where(or_(_WATCH.c.expires_at.is_(None), _WATCH.c.expires_at > moment))
            .distinct()
        )
        codes = {str(row[0]) for row in positions if row[0]}
        codes.update(str(row[0]) for row in orders if row[0])
        codes.update(str(row[0]) for row in watch if row[0])
        return sorted(codes)


class SubscribedAgentStreamScope:
    """`scope=agent` 的范围：重点范围 ∪ 本 agent 活跃订阅（M3；仍只读、按归属隔离）。"""

    def __init__(
        self,
        inner: SqlAgentStreamScope,
        registry: StreamSubscriptionRegistryPort | None,
    ) -> None:
        self._inner = inner
        self._registry = registry

    async def focus_codes(self, agent_id: UUID, now: datetime) -> list[str]:
        codes = set(await self._inner.focus_codes(agent_id, now))
        if self._registry is not None:
            codes.update(self._registry.active_codes(agent_id, now=now))
        return sorted(codes)


__all__ = ["SqlAgentStreamScope", "SubscribedAgentStreamScope"]
