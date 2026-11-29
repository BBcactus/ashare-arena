"""`AgentProfilePort` 的适配器：trading 只读 identity 的 agent 档案。

依赖方向上是 `trading/infrastructure → identity/infrastructure`（同 competition 的
`SqlAgentDirectory`），domain/application 仍不认识 identity——它们只看到 `AgentProfile`。
熔断巡检要用「该账户所属 agent 的 mandate」判阈值，还得把 `agent_id` 写进事件载荷。
"""
from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope
from app.trading.domain.mandate import AgentProfile, MandateLimits


def _profile(agent) -> AgentProfile | None:
    if agent is None:
        return None
    mandate = agent.mandate
    return AgentProfile(
        agent_id=agent.id,
        limits=MandateLimits(
            max_position_pct=Decimal(str(mandate.max_position_pct)),
            max_gross_pct=Decimal(str(mandate.max_gross_pct)),
            max_daily_loss_pct=Decimal(str(mandate.max_daily_loss_pct)),
            max_trades_per_day=int(mandate.max_trades_per_day),
        ),
    )


class SqlAgentProfileAdapter:
    async def profile_of_agent(self, agent_id: UUID) -> AgentProfile | None:
        async with session_scope() as session:
            agent = await SqlIdentityRepository(session).get_agent(agent_id)
        return _profile(agent)

    async def profile_of_principal(self, principal_id: UUID) -> AgentProfile | None:
        async with session_scope() as session:
            agent = await SqlIdentityRepository(session).get_agent_by_principal(principal_id)
        return _profile(agent)
