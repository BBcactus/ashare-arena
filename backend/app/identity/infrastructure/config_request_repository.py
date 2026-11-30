"""`AgentConfigRequestPort` 的 SQLAlchemy 实现（D4 申请-批准台账）。

只搬行不做业务判断；提交由调用方（用例里的 `repo.commit()` / 路由的 `session.commit()`）
统一收口。审批时 `lock()` 用 `SELECT ... FOR UPDATE` 锁住申请行，两个 owner 同时点「批准」
只有一个能走到改角色那一步，另一个拿到 `not_pending`。
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.domain.config_requests import (
    STATUS_PENDING,
    AgentConfigRequest,
)
from app.identity.infrastructure.models import Agent as AgentRow
from app.identity.infrastructure.models import AgentConfigRequestRow


def _to_domain(
    row: AgentConfigRequestRow, *, agent_name: str | None = None
) -> AgentConfigRequest:
    return AgentConfigRequest(
        id=int(row.id),
        agent_id=row.agent_id,
        owner_user_id=row.owner_user_id,
        kind=str(row.kind),
        current=str(row.current),
        requested=str(row.requested),
        reason=str(row.reason),
        status=str(row.status),
        requested_at=row.requested_at,
        requested_by=str(row.requested_by),
        decided_at=row.decided_at,
        decided_by=row.decided_by,
        decision_note=row.decision_note,
        event_id=int(row.event_id) if row.event_id is not None else None,
        agent_name=agent_name,
    )


class SqlAgentConfigRequestRepository:
    """`agent_config_request` 表读写。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(
        self,
        *,
        agent_id: UUID,
        owner_user_id: UUID | None,
        kind: str,
        current: str,
        requested: str,
        reason: str,
        requested_by: str,
        requested_at: datetime,
    ) -> AgentConfigRequest:
        row = AgentConfigRequestRow(
            agent_id=agent_id,
            owner_user_id=owner_user_id,
            kind=kind,
            current=current,
            requested=requested,
            reason=reason,
            status=STATUS_PENDING,
            requested_by=requested_by,
            requested_at=requested_at,
        )
        self.session.add(row)
        # flush 出 id：事件 payload 要带 request_id，事件行也要在同一事务里落库
        await self.session.flush()
        return _to_domain(row)

    async def pending(self, agent_id: UUID, kind: str) -> AgentConfigRequest | None:
        row = (
            await self.session.execute(
                select(AgentConfigRequestRow)
                .where(AgentConfigRequestRow.agent_id == agent_id)
                .where(AgentConfigRequestRow.kind == kind)
                .where(AgentConfigRequestRow.status == STATUS_PENDING)
            )
        ).scalar_one_or_none()
        return _to_domain(row) if row is not None else None

    async def lock(self, request_id: int) -> AgentConfigRequest | None:
        """按 id 取申请并加行锁（审批用；同一申请并发审批只有先到的能过）。"""
        row = (
            await self.session.execute(
                select(AgentConfigRequestRow)
                .where(AgentConfigRequestRow.id == request_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        name = (
            await self.session.execute(
                select(AgentRow.name).where(AgentRow.id == row.agent_id)
            )
        ).scalar_one_or_none()
        return _to_domain(row, agent_name=str(name) if name is not None else None)

    async def list_for_owner(
        self,
        owner_user_id: UUID,
        *,
        status: str | None = None,
        agent_id: UUID | None = None,
        limit: int = 50,
    ) -> list[AgentConfigRequest]:
        stmt = (
            select(AgentConfigRequestRow, AgentRow.name)
            .join(AgentRow, AgentRow.id == AgentConfigRequestRow.agent_id)
            .where(AgentConfigRequestRow.owner_user_id == owner_user_id)
            .order_by(AgentConfigRequestRow.id.desc())
            .limit(limit)
        )
        if status is not None:
            stmt = stmt.where(AgentConfigRequestRow.status == status)
        if agent_id is not None:
            stmt = stmt.where(AgentConfigRequestRow.agent_id == agent_id)
        rows = (await self.session.execute(stmt)).all()
        return [_to_domain(row, agent_name=str(name)) for row, name in rows]

    async def list_for_agent(
        self, agent_id: UUID, *, limit: int = 20
    ) -> list[AgentConfigRequest]:
        rows = (
            await self.session.execute(
                select(AgentConfigRequestRow)
                .where(AgentConfigRequestRow.agent_id == agent_id)
                .order_by(AgentConfigRequestRow.id.desc())
                .limit(limit)
            )
        ).scalars().all()
        return [_to_domain(row) for row in rows]

    async def mark(
        self,
        request_id: int,
        *,
        status: str,
        decided_by: str,
        decided_at: datetime,
        note: str | None = None,
        event_id: int | None = None,
    ) -> None:
        row = await self.session.get(AgentConfigRequestRow, request_id)
        if row is None:
            return
        row.status = status
        row.decided_by = decided_by
        row.decided_at = decided_at
        row.decision_note = note
        if event_id is not None:
            row.event_id = event_id
        await self.session.flush()


__all__ = ["SqlAgentConfigRequestRepository"]
