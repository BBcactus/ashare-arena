"""`IdentityRepositoryPort` 的 PostgreSQL 实现。"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.domain.models import (
    AccessLevel,
    Agent,
    AgentStatus,
    ApiKey,
    ApiKeyStatus,
    AutoLevel,
    Mandate,
    PairingCode,
    Principal,
    PrincipalKind,
    PrincipalSession,
    SessionKind,
    UserAccount,
)
from app.identity.infrastructure.models import (
    Agent as AgentRow,
)
from app.identity.infrastructure.models import (
    ApiKey as ApiKeyRow,
)
from app.identity.infrastructure.models import (
    PairingCode as PairingCodeRow,
)
from app.identity.infrastructure.models import (
    Principal as PrincipalRow,
)
from app.identity.infrastructure.models import (
    PrincipalSession as SessionRow,
)
from app.identity.infrastructure.models import (
    UserAccount as UserAccountRow,
)


def _principal(row: PrincipalRow) -> Principal:
    return Principal(
        id=row.id,
        kind=PrincipalKind(row.kind),
        display_name=row.display_name,
        created_at=row.created_at,
    )


def _agent(row: AgentRow) -> Agent:
    return Agent(
        id=row.id,
        principal_id=row.principal_id,
        name=row.name,
        role=row.role,
        mandate=Mandate(
            capital=Decimal(str(row.capital)),
            max_position_pct=Decimal(str(row.max_position_pct)),
            max_gross_pct=Decimal(str(row.max_gross_pct)),
            max_daily_loss_pct=Decimal(str(row.max_daily_loss_pct)),
            max_trades_per_day=int(row.max_trades_per_day),
        ),
        status=AgentStatus(row.status),
        auto_level=AutoLevel(row.auto_level),
        autoexec_enabled=bool(row.autoexec_enabled),
        memory_namespace=row.memory_namespace,
        owner_user_id=row.owner_user_id,
        playbook_id=row.playbook_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _user_account(row: UserAccountRow) -> UserAccount:
    return UserAccount(
        id=row.id,
        principal_id=row.principal_id,
        username=row.username,
        display_name=row.display_name,
        status=row.status,
        last_login_at=row.last_login_at,
        created_at=row.created_at,
    )


def _api_key(row: ApiKeyRow) -> ApiKey:
    return ApiKey(
        id=row.id,
        principal_id=row.principal_id,
        name=row.name,
        status=ApiKeyStatus(row.status),
        expires_at=row.expires_at,
        last_used_at=row.last_used_at,
        created_at=row.created_at,
        revoked_at=row.revoked_at,
    )


def _pairing(row: PairingCodeRow) -> PairingCode:
    return PairingCode(
        id=row.id,
        principal_id=row.principal_id,
        agent_id=row.agent_id,
        code_hash=row.code_hash,
        expires_at=row.expires_at,
        used_at=row.used_at,
        created_at=row.created_at,
    )


def _session(row: SessionRow) -> PrincipalSession:
    return PrincipalSession(
        session_id=row.session_id,
        principal_id=row.principal_id,
        agent_id=row.agent_id,
        kind=SessionKind(row.kind),
        origin=row.origin,
        access=AccessLevel(row.access),
        run_id=row.run_id,
        revoked_at=row.revoked_at,
        created_at=row.created_at,
    )


class SqlIdentityRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def commit(self) -> None:
        await self.session.commit()

    # -- principal / agent ------------------------------------------------

    async def create_principal(self, *, kind: str, display_name: str) -> Principal:
        row = PrincipalRow(kind=kind, display_name=display_name)
        self.session.add(row)
        await self.session.flush()
        return _principal(row)

    async def get_principal(self, principal_id: int) -> Principal | None:
        row = await self.session.get(PrincipalRow, principal_id)
        return _principal(row) if row is not None else None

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
        owner_user_id: int | None = None,
    ) -> Agent:
        row = AgentRow(
            principal_id=principal_id,
            name=name,
            role=role,
            capital=capital,
            max_position_pct=max_position_pct,
            max_gross_pct=max_gross_pct,
            max_daily_loss_pct=max_daily_loss_pct,
            max_trades_per_day=max_trades_per_day,
            auto_level=auto_level,
            memory_namespace=memory_namespace,
            playbook_id=playbook_id,
            owner_user_id=owner_user_id,
            status=AgentStatus.ACTIVE.value,
        )
        self.session.add(row)
        await self.session.flush()
        return _agent(row)

    async def get_agent(self, agent_id: int) -> Agent | None:
        row = await self.session.get(AgentRow, agent_id)
        return _agent(row) if row is not None else None

    async def get_agent_by_principal(self, principal_id: int) -> Agent | None:
        stmt = select(AgentRow).where(AgentRow.principal_id == principal_id)
        row = (await self.session.execute(stmt)).scalars().first()
        return _agent(row) if row is not None else None

    async def list_agents(self) -> list[Agent]:
        rows = (await self.session.execute(select(AgentRow).order_by(AgentRow.id))).scalars()
        return [_agent(r) for r in rows]

    async def list_agents_by_owner(self, owner_user_id: int) -> list[Agent]:
        rows = (
            await self.session.execute(
                select(AgentRow)
                .where(AgentRow.owner_user_id == owner_user_id)
                .order_by(AgentRow.id)
            )
        ).scalars()
        return [_agent(r) for r in rows]

    # -- 用户账号（前端登录） ----------------------------------------------

    async def create_user_account(
        self,
        *,
        principal_id: int,
        username: str,
        password_hash: str,
        display_name: str,
    ) -> UserAccount:
        row = UserAccountRow(
            principal_id=principal_id,
            username=username,
            password_hash=password_hash,
            display_name=display_name,
        )
        self.session.add(row)
        await self.session.flush()
        return _user_account(row)

    async def get_user_by_username(self, username: str) -> UserAccount | None:
        row = (
            await self.session.execute(
                select(UserAccountRow).where(UserAccountRow.username == username)
            )
        ).scalar_one_or_none()
        return _user_account(row) if row is not None else None

    async def get_user_by_principal(self, principal_id: int) -> UserAccount | None:
        row = (
            await self.session.execute(
                select(UserAccountRow).where(UserAccountRow.principal_id == principal_id)
            )
        ).scalar_one_or_none()
        return _user_account(row) if row is not None else None

    async def get_password_hash(self, user_account_id: int) -> str | None:
        return (
            await self.session.execute(
                select(UserAccountRow.password_hash).where(UserAccountRow.id == user_account_id)
            )
        ).scalar_one_or_none()

    async def touch_user_login(self, user_account_id: int, *, at: datetime) -> None:
        await self.session.execute(
            update(UserAccountRow)
            .where(UserAccountRow.id == user_account_id)
            .values(last_login_at=at)
        )

    # -- apikey -----------------------------------------------------------

    async def create_api_key(
        self,
        *,
        principal_id: int,
        key_hash: str,
        name: str,
        expires_at: datetime | None,
    ) -> ApiKey:
        row = ApiKeyRow(
            principal_id=principal_id,
            key_hash=key_hash,
            name=name,
            expires_at=expires_at,
            status=ApiKeyStatus.ACTIVE.value,
        )
        self.session.add(row)
        await self.session.flush()
        return _api_key(row)

    async def get_api_key_by_hash(self, key_hash: str) -> ApiKey | None:
        stmt = select(ApiKeyRow).where(ApiKeyRow.key_hash == key_hash)
        row = (await self.session.execute(stmt)).scalars().first()
        return _api_key(row) if row is not None else None

    async def get_api_key_by_id(self, key_id: int) -> ApiKey | None:
        row = await self.session.get(ApiKeyRow, key_id)
        return _api_key(row) if row is not None else None

    async def touch_api_key(self, key_id: int, at: datetime) -> None:
        await self.session.execute(
            update(ApiKeyRow).where(ApiKeyRow.id == key_id).values(last_used_at=at)
        )

    async def revoke_api_key(self, key_id: int, at: datetime) -> None:
        await self.session.execute(
            update(ApiKeyRow)
            .where(ApiKeyRow.id == key_id)
            .values(status=ApiKeyStatus.REVOKED.value, revoked_at=at)
        )

    async def list_api_keys(self, principal_id: int) -> list[ApiKey]:
        stmt = (
            select(ApiKeyRow)
            .where(ApiKeyRow.principal_id == principal_id)
            .order_by(ApiKeyRow.id.desc())
        )
        rows = (await self.session.execute(stmt)).scalars()
        return [_api_key(r) for r in rows]

    # -- pairing ----------------------------------------------------------

    async def create_pairing_code(
        self,
        *,
        principal_id: int,
        agent_id: int | None,
        code_hash: str,
        expires_at: datetime,
    ) -> PairingCode:
        row = PairingCodeRow(
            principal_id=principal_id,
            agent_id=agent_id,
            code_hash=code_hash,
            expires_at=expires_at,
        )
        self.session.add(row)
        await self.session.flush()
        return _pairing(row)

    async def get_pairing_by_hash(self, code_hash: str) -> PairingCode | None:
        stmt = select(PairingCodeRow).where(PairingCodeRow.code_hash == code_hash)
        row = (await self.session.execute(stmt)).scalars().first()
        return _pairing(row) if row is not None else None

    async def mark_pairing_used(self, pairing_id: int, at: datetime) -> None:
        await self.session.execute(
            update(PairingCodeRow).where(PairingCodeRow.id == pairing_id).values(used_at=at)
        )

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
    ) -> PrincipalSession:
        row = SessionRow(
            session_id=session_id,
            principal_id=principal_id,
            agent_id=agent_id,
            kind=kind,
            origin=origin,
            access=access,
            token_hash=token_hash,
            run_id=run_id,
        )
        self.session.add(row)
        await self.session.flush()
        return _session(row)

    async def get_session(self, session_id: str) -> PrincipalSession | None:
        row = await self.session.get(SessionRow, session_id)
        return _session(row) if row is not None else None

    async def revoke_sessions_for_agent(self, agent_id: int, at: datetime) -> int:
        result = await self.session.execute(
            update(SessionRow)
            .where(SessionRow.agent_id == agent_id, SessionRow.revoked_at.is_(None))
            .values(revoked_at=at)
        )
        return int(result.rowcount or 0)
