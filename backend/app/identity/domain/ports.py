"""身份接入的仓储端口（domain 层）。"""
from __future__ import annotations

from datetime import datetime
from typing import Protocol

from app.identity.domain.models import (
    Agent,
    ApiKey,
    PairingCode,
    Principal,
    PrincipalSession,
)


class IdentityRepositoryPort(Protocol):
    # -- principal / agent ------------------------------------------------

    async def create_principal(self, *, kind: str, display_name: str) -> Principal: ...

    async def get_principal(self, principal_id: int) -> Principal | None: ...

    async def create_agent(
        self,
        *,
        principal_id: int,
        name: str,
        role: str,
        capital: float,
        max_position_pct: float,
        max_gross_pct: float,
        max_daily_loss_pct: float,
        max_trades_per_day: int,
        auto_level: str,
        memory_namespace: str,
        playbook_id: int | None = None,
    ) -> Agent: ...

    async def get_agent(self, agent_id: int) -> Agent | None: ...

    async def get_agent_by_principal(self, principal_id: int) -> Agent | None: ...

    async def list_agents(self) -> list[Agent]: ...

    # -- apikey -----------------------------------------------------------

    async def create_api_key(
        self,
        *,
        principal_id: int,
        key_hash: str,
        name: str,
        expires_at: datetime | None,
    ) -> ApiKey: ...

    async def get_api_key_by_hash(self, key_hash: str) -> ApiKey | None: ...

    async def get_api_key_by_id(self, key_id: int) -> ApiKey | None: ...

    async def touch_api_key(self, key_id: int, at: datetime) -> None: ...

    async def revoke_api_key(self, key_id: int, at: datetime) -> None: ...

    async def list_api_keys(self, principal_id: int) -> list[ApiKey]: ...

    # -- pairing ----------------------------------------------------------

    async def create_pairing_code(
        self,
        *,
        principal_id: int,
        agent_id: int | None,
        code_hash: str,
        expires_at: datetime,
    ) -> PairingCode: ...

    async def get_pairing_by_hash(self, code_hash: str) -> PairingCode | None: ...

    async def mark_pairing_used(self, pairing_id: int, at: datetime) -> None: ...

    # -- session ----------------------------------------------------------

    async def create_session(
        self,
        *,
        session_id: str,
        principal_id: int,
        agent_id: int | None,
        kind: str,
        origin: str,
        access: str,
        token_hash: str | None = None,
        run_id: int | None = None,
    ) -> PrincipalSession: ...

    async def get_session(self, session_id: str) -> PrincipalSession | None: ...

    async def revoke_sessions_for_agent(self, agent_id: int, at: datetime) -> int: ...

    async def commit(self) -> None: ...
