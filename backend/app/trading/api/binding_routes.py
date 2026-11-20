"""用户通道的账户与绑定管理：把自己的证券账户授权给某个 agent。

三条口径（用户 2026-11-20 定）：
1. agent 只能操作**绑定过**的账户（解析见 `orders.resolve_account`）；
2. 账户所有权 = `capital_account.principal_id` 属于当前用户或其名下 agent；
3. 绑定是授权叠加层，不动账户归属。
"""

from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app.identity.api.deps import UserDep
from app.identity.application.users import ListMyAgents
from app.identity.domain.models import Agent
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import NotFound
from app.trading.application.binding import (
    BindAccount,
    CreateAccount,
    ListAgentAccounts,
    SetDefaultAccount,
    UnbindAccount,
)
from app.trading.infrastructure.sql_repository import SqlTradingRepository

router = APIRouter(prefix="/api/v1", tags=["trading"])


class CreateAccountBody(BaseModel):
    initial_capital: float = Field(1_000_000.0, gt=0, le=1_000_000_000)


class BindBody(BaseModel):
    account_id: int = Field(..., ge=1)
    is_default: bool = False


async def _own_agents(session, user) -> list[Agent]:
    return await ListMyAgents(SqlIdentityRepository(session)).execute(user.user.id)


async def _owned_agent(session, user, agent_id: int) -> Agent:
    for agent in await _own_agents(session, user):
        if agent.id == agent_id:
            return agent
    raise NotFound("agent 不存在", code="agent.not_owned")


def _account_payload(account, *, bound_agent_ids: list[int] | None = None) -> dict[str, object]:
    payload: dict[str, object] = {
        "account_id": account.id,
        "principal_id": account.principal_id,
        "source": account.source,
        "currency": account.currency,
        "initial_capital": float(account.initial_capital),
        "cash": float(account.cash),
        "available_cash": float(account.available_cash),
    }
    if bound_agent_ids is not None:
        payload["bound_agent_ids"] = bound_agent_ids
    return payload


@router.get("/my/accounts")
async def my_accounts(user: UserDep, request: Request):
    """我的账户（含名下 agent 的账户），带「已授权给哪些 agent」。"""
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        principals = {user.principal_id}
        for agent in await _own_agents(session, user):
            principals.add(agent.principal_id)
        items = []
        for principal_id in principals:
            for account in await repo.list_accounts_by_principal(principal_id):
                bindings = await repo.list_bindings_by_account(account.id)
                items.append(
                    _account_payload(
                        account, bound_agent_ids=[b.agent_id for b in bindings]
                    )
                )
    return api_ok({"items": items, "count": len(items)})


@router.post("/my/accounts")
async def create_my_account(user: UserDep, request: Request, body: CreateAccountBody):
    trading = request.app.state.trading
    async with trading.repo_scope() as repo:
        account = await CreateAccount(repo).execute(
            principal_id=user.principal_id,
            initial_capital=Decimal(str(body.initial_capital)),
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="human",
                actor_id=user.username,
                action="my.account.create",
                subject_type="account",
                subject_id=str(account.id),
                result="success",
                detail={"initial_capital": str(account.initial_capital)},
            ),
        )
        await repo.commit()
    return api_ok(_account_payload(account, bound_agent_ids=[]))


@router.get("/my/agents/{agent_id}/accounts")
async def my_agent_accounts(user: UserDep, request: Request, agent_id: int):
    trading = request.app.state.trading
    async with trading.repo_scope() as repo:
        async with session_scope() as session:
            await _owned_agent(session, user, agent_id)
        pairs = await ListAgentAccounts(repo).execute(agent_id)
    items = [
        {**binding.to_payload(), **_account_payload(account)}
        for binding, account in pairs
    ]
    return api_ok({"items": items, "count": len(items)})


@router.post("/my/agents/{agent_id}/accounts")
async def bind_my_account(
    user: UserDep, request: Request, agent_id: int, body: BindBody
):
    trading = request.app.state.trading
    async with trading.repo_scope() as repo:
        async with session_scope() as session:
            agent = await _owned_agent(session, user, agent_id)
        account = await repo.get_account(body.account_id)
        allowed = {user.principal_id, agent.principal_id}
        if account is None or account.principal_id not in allowed:
            # 与「不存在」同码：不暴露别人账户是否存在
            raise NotFound("账户不存在", code="account.not_found")
        binding, created = await BindAccount(repo).execute(
            agent_id=agent_id,
            account_id=body.account_id,
            is_default=body.is_default,
            owner_user_id=user.user.id,
            created_by=f"user:{user.username}",
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="human",
                actor_id=user.username,
                action="my.agent.account.bind",
                subject_type="binding",
                subject_id=str(binding.id),
                result="success",
                detail={
                    "agent_id": agent_id,
                    "account_id": body.account_id,
                    "is_default": binding.is_default,
                    "created": created,
                },
            ),
        )
        await repo.commit()
    # 口径提示：mandate.capital 是授权额度，账户 initial_capital 是实际本金，两者不一致不拒绝但要说清
    warnings: list[str] = []
    if agent.mandate is not None and account.initial_capital != agent.mandate.capital:
        warnings.append(
            f"账户初始资金 {account.initial_capital} 与 agent 授权额度 "
            f"{agent.mandate.capital} 不一致：权益按账户算，风控比例按授权额度算"
        )
    return api_ok(
        {**binding.to_payload(), "created": created, "warnings": warnings}
    )


@router.delete("/my/agents/{agent_id}/accounts/{account_id}")
async def unbind_my_account(user: UserDep, request: Request, agent_id: int, account_id: int):
    trading = request.app.state.trading
    async with trading.repo_scope() as repo:
        async with session_scope() as session:
            await _owned_agent(session, user, agent_id)
        binding, promoted = await UnbindAccount(repo).execute(
            agent_id=agent_id, account_id=account_id
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="human",
                actor_id=user.username,
                action="my.agent.account.unbind",
                subject_type="binding",
                subject_id=str(binding.id),
                result="success",
                detail={
                    "agent_id": agent_id,
                    "account_id": account_id,
                    "promoted_default_account_id": promoted,
                },
            ),
        )
        await repo.commit()
    return api_ok(
        {
            "binding": binding.to_payload(),
            "promoted_default_account_id": promoted,
        }
    )


@router.post("/my/agents/{agent_id}/accounts/{account_id}/default")
async def set_default_my_account(
    user: UserDep, request: Request, agent_id: int, account_id: int
):
    trading = request.app.state.trading
    async with trading.repo_scope() as repo:
        async with session_scope() as session:
            await _owned_agent(session, user, agent_id)
        binding = await SetDefaultAccount(repo).execute(
            agent_id=agent_id, account_id=account_id
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="human",
                actor_id=user.username,
                action="my.agent.account.default",
                subject_type="binding",
                subject_id=str(binding.id),
                result="success",
                detail={"agent_id": agent_id, "account_id": account_id},
            ),
        )
        await repo.commit()
    return api_ok(binding.to_payload())
