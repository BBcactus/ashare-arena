"""`AdminAgentPort` 的 SQLAlchemy 实现（后台 agent 写操作专用窄 adapter）。

后台只动 `agent.status` / `agent` 的四列 mandate / `apikey.status`，不往 `identity`
的宽仓储里塞后台专用方法；跟 `admin_binding_repository` 一样按需开窄端口。
写入只 `flush()` 不 `commit()`，事务边界在 api 层的 `session_scope()`。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.application.admin_agent_ops import AgentAdminState
from app.identity.domain.models import ApiKey, ApiKeyStatus, Mandate
from app.identity.infrastructure.models import Agent as AgentRow
from app.identity.infrastructure.models import ApiKey as ApiKeyRow
from app.shared.kernel.errors import NotFound


def _to_api_key(row: ApiKeyRow) -> ApiKey:
    return ApiKey(
        id=row.id,
        principal_id=row.principal_id,
        name=row.name,
        status=ApiKeyStatus(row.status),
        expires_at=row.expires_at,
        last_used_at=row.last_used_at,
        created_at=row.created_at,
        revoked_at=row.revoked_at,
        user_credential_version=row.user_credential_version,
    )


def _mandate_of(row: AgentRow) -> Mandate:
    """`PCT` 是 `Numeric(5, 4)`，asyncpg 读出来是 Decimal；走 str 兼容 float 驱动。"""
    return Mandate(
        max_position_pct=Decimal(str(row.max_position_pct)),
        max_gross_pct=Decimal(str(row.max_gross_pct)),
        max_daily_loss_pct=Decimal(str(row.max_daily_loss_pct)),
        max_trades_per_day=int(row.max_trades_per_day),
    )


class SqlAdminAgentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_state(self, agent_id: UUID) -> AgentAdminState | None:
        row = await self._session.get(AgentRow, agent_id)
        if row is None:
            return None
        return AgentAdminState(
            agent_id=row.id,
            principal_id=row.principal_id,
            status=row.status,
            mandate=_mandate_of(row),
            autoexec_enabled=bool(row.autoexec_enabled),
            capabilities_override=(
                tuple(str(item) for item in row.capabilities_override)
                if isinstance(row.capabilities_override, list)
                else None
            ),
        )

    async def set_status(self, agent_id: UUID, status: str) -> str:
        row = await self._session.get(AgentRow, agent_id)
        if row is None:  # 用例已查过；并发删掉时按 404 处理，不写幽灵行
            raise NotFound(f"agent {agent_id} 不存在", code="agent.not_found")
        row.status = status
        await self._session.flush()
        return row.status

    async def set_mandate(self, agent_id: UUID, mandate: Mandate) -> Mandate:
        row = await self._session.get(AgentRow, agent_id)
        if row is None:
            raise NotFound(f"agent {agent_id} 不存在", code="agent.not_found")
        row.max_position_pct = float(mandate.max_position_pct)
        row.max_gross_pct = float(mandate.max_gross_pct)
        row.max_daily_loss_pct = float(mandate.max_daily_loss_pct)
        row.max_trades_per_day = mandate.max_trades_per_day
        await self._session.flush()
        return _mandate_of(row)

    async def set_autoexec(self, agent_id: UUID, enabled: bool) -> bool:
        row = await self._session.get(AgentRow, agent_id)
        if row is None:
            raise NotFound(f"agent {agent_id} 不存在", code="agent.not_found")
        row.autoexec_enabled = bool(enabled)
        await self._session.flush()
        return bool(row.autoexec_enabled)

    async def set_capabilities_override(
        self, agent_id: UUID, value: list[str] | None
    ) -> list[str] | None:
        row = await self._session.get(AgentRow, agent_id)
        if row is None:
            raise NotFound(f"agent {agent_id} 不存在", code="agent.not_found")
        # None = 删除覆盖（跟随角色）。显式写 NULL，不能留旧数组。
        row.capabilities_override = value
        await self._session.flush()
        return (
            [str(item) for item in row.capabilities_override]
            if isinstance(row.capabilities_override, list)
            else None
        )

    async def list_api_keys(self, principal_id: UUID) -> list[ApiKey]:
        rows = (
            await self._session.execute(
                select(ApiKeyRow)
                .where(ApiKeyRow.principal_id == principal_id)
                .order_by(ApiKeyRow.id.desc())
            )
        ).scalars()
        return [_to_api_key(row) for row in rows]

    async def get_api_key(self, key_id: int) -> ApiKey | None:
        row = await self._session.get(ApiKeyRow, key_id)
        return _to_api_key(row) if row is not None else None

    async def revoke_api_key(self, key_id: int, at: datetime) -> ApiKey:
        row = await self._session.get(ApiKeyRow, key_id)
        if row is None:
            raise NotFound(f"apikey {key_id} 不存在", code="apikey.not_found")
        row.status = ApiKeyStatus.REVOKED.value
        row.revoked_at = at
        await self._session.flush()
        return _to_api_key(row)


__all__ = ["SqlAdminAgentRepository"]
