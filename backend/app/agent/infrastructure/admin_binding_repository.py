"""`AgentBindingPort` 的 SQLAlchemy 实现。

后台的绑定面板要跨 agent（`identity`）与 strategy（`role` / `playbook`）两域，
但只读两列、写两列，不值得给两边各开一个新仓储方法；这里是后台专用的窄 adapter。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.application.admin_binding import AgentBinding
from app.identity.infrastructure.models import Agent as AgentRow
from app.identity.infrastructure.models import AgentPlaybookLink as AgentPlaybookLinkRow
from app.shared.kernel.errors import NotFound
from app.strategy.infrastructure.models import PlaybookRow, RoleRow


class SqlAgentBindingRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_binding(self, agent_id: UUID) -> AgentBinding | None:
        row = await self._session.get(AgentRow, agent_id)
        if row is None:
            return None
        return AgentBinding(agent_id=row.id, role=row.role, playbook_id=row.playbook_id)

    async def role_exists(self, name: str) -> bool:
        found = await self._session.scalar(select(RoleRow.name).where(RoleRow.name == name))
        return found is not None

    async def playbook_exists(self, playbook_id: int) -> bool:
        found = await self._session.scalar(
            select(PlaybookRow.id).where(PlaybookRow.id == playbook_id)
        )
        return found is not None

    async def update_binding(
        self, agent_id: UUID, *, role: str, playbook_id: int | None
    ) -> AgentBinding:
        row = await self._session.get(AgentRow, agent_id)
        if row is None:  # 用例已查过；并发删掉时按 404 处理，不写幽灵行
            raise NotFound(f"agent {agent_id} 不存在", code="agent.not_found")
        row.role = role
        row.playbook_id = playbook_id
        if playbook_id is not None:
            # 后台把某个附加打法提成主绑定：附加表里同 id 的行删掉，主不能同时是附加。
            await self._session.execute(
                delete(AgentPlaybookLinkRow).where(
                    AgentPlaybookLinkRow.agent_id == agent_id,
                    AgentPlaybookLinkRow.playbook_id == playbook_id,
                )
            )
        await self._session.flush()
        return AgentBinding(agent_id=row.id, role=row.role, playbook_id=row.playbook_id)
