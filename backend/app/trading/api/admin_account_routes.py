"""管理后台：资本账户管理（`docs/admin-console.md` §3.6）。

个人账户不再由用户在前端创建/改名/归档，统一由管理员在这里操作；
用户侧只保留只读浏览（`/my/accounts`）。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import NotFound
from app.shared.kernel.query import reject_unknown_query_params
from app.trading.api.binding_routes import _account_payload, _container
from app.trading.application.binding import (
    ArchiveAccount,
    BindAccount,
    CreateAccount,
    DeleteAccount,
    RenameAccount,
    RestoreAccount,
    UnbindAccount,
)
from app.trading.application.capital import AdminGrantCapital, ListUserCapitals

router = APIRouter(
    prefix="/api/v1/admin", tags=["admin-account"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)
_AdminDep = Annotated[AdminPrincipal, Depends(require_admin("account:account:read"))]
_AdminWriteDep = Annotated[AdminPrincipal, Depends(require_admin("account:account:write"))]
_AgentReadDep = Annotated[AdminPrincipal, Depends(require_admin("agent:agent:read"))]


class AdminCreateAccountBody(BaseModel):
    principal_id: int = Field(..., ge=1)
    name: str = Field("", max_length=32)
    initial_capital: float = Field(1_000_000.0, gt=0, le=1_000_000_000)


class AdminRenameAccountBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=32)


class AdminBindBody(BaseModel):
    agent_id: int = Field(..., ge=1)
    is_default: bool = False


@router.get("/principals")
async def admin_principals(admin: _AdminDep):
    """建账户时选归属人：只列人类主体（owner/user）。"""
    async with session_scope() as session:
        rows = await SqlIdentityRepository(session).list_principals()
    return api_ok(
        {
            "items": [
                {
                    "principal_id": p.id,
                    "kind": p.kind.value if hasattr(p.kind, "value") else str(p.kind),
                    "display_name": p.display_name,
                }
                for p in rows
                if str(getattr(p.kind, "value", p.kind)) != "agent"
            ]
        }
    )


@router.get("/accounts")
async def admin_accounts(
    request: Request,
    admin: _AdminDep,
    principal_id: int | None = Query(None, ge=1),
    include_archived: bool = Query(True),
):
    container = _container(request)
    async with container.repo_scope() as repo:
        accounts = await repo.list_accounts()
        items = []
        for account in accounts:
            if principal_id is not None and account.principal_id != principal_id:
                continue
            if account.archived and not include_archived:
                continue
            bindings = await repo.list_bindings_by_account(account.id)
            item = _account_payload(
                account, bound_agent_ids=[b.agent_id for b in bindings]
            )
            item["contest_id"] = account.contest_id
            item["owner_agent_id"] = account.owner_agent_id
            items.append(item)
    items.sort(key=lambda item: (bool(item["archived"]), item["account_id"]))
    return api_ok({"items": items, "count": len(items)})


@router.post("/accounts")
async def admin_create_account(request: Request, body: AdminCreateAccountBody, admin: _AdminWriteDep):
    container = _container(request)
    async with container.repo_scope() as repo:
        if await SqlIdentityRepository(repo.session).get_principal(body.principal_id) is None:
            raise NotFound(f"归属人不存在: {body.principal_id}", code="principal.not_found")
        account = await CreateAccount(repo).execute(
            principal_id=body.principal_id,
            initial_capital=Decimal(str(body.initial_capital)),
            name=body.name,
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.account.create",
                subject_type="account",
                subject_id=str(account.id),
                result="success",
                detail={
                    "principal_id": body.principal_id,
                    "name": account.name,
                    "initial_capital": str(account.initial_capital),
                },
            ),
        )
        await repo.commit()
    return api_ok(_account_payload(account, bound_agent_ids=[]))


@router.patch("/accounts/{account_id}")
async def admin_rename_account(
    request: Request, account_id: int, body: AdminRenameAccountBody, admin: _AdminWriteDep
):
    container = _container(request)
    async with container.repo_scope() as repo:
        account = await RenameAccount(repo).execute(account_id=account_id, name=body.name)
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.account.rename",
                subject_type="account",
                subject_id=str(account_id),
                result="success",
                detail={"name": account.name},
            ),
        )
        await repo.commit()
        bindings = await repo.list_bindings_by_account(account_id)
    return api_ok(_account_payload(account, bound_agent_ids=[b.agent_id for b in bindings]))


@router.post("/accounts/{account_id}/archive")
async def admin_archive_account(request: Request, account_id: int, admin: _AdminWriteDep):
    container = _container(request)
    async with container.repo_scope() as repo:
        account = await ArchiveAccount(repo).execute(account_id=account_id)
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.account.archive",
                subject_type="account",
                subject_id=str(account_id),
                result="success",
            ),
        )
        await repo.commit()
    return api_ok(_account_payload(account, bound_agent_ids=[]))


@router.post("/accounts/{account_id}/unarchive")
async def admin_unarchive_account(request: Request, account_id: int, admin: _AdminWriteDep):
    container = _container(request)
    async with container.repo_scope() as repo:
        account = await RestoreAccount(repo).execute(account_id=account_id)
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.account.unarchive",
                subject_type="account",
                subject_id=str(account_id),
                result="success",
            ),
        )
        await repo.commit()
    return api_ok(_account_payload(account, bound_agent_ids=[]))


@router.delete("/accounts/{account_id}")
async def admin_delete_account(request: Request, account_id: int, admin: _AdminWriteDep):
    container = _container(request)
    async with container.repo_scope() as repo:
        counts = await DeleteAccount(repo).execute(account_id=account_id)
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.account.delete",
                subject_type="account",
                subject_id=str(account_id),
                result="success",
                detail=counts,
            ),
        )
        await repo.commit()
    return api_ok({"account_id": account_id, "deleted": True})


@router.post("/accounts/{account_id}/bind")
async def admin_bind_account(
    request: Request, account_id: int, body: AdminBindBody, admin: _AdminWriteDep
):
    container = _container(request)
    async with container.repo_scope() as repo:
        if await SqlIdentityRepository(repo.session).get_agent(body.agent_id) is None:
            raise NotFound(f"agent 不存在: {body.agent_id}", code="agent.not_found")
        binding, created = await BindAccount(repo).execute(
            agent_id=body.agent_id,
            account_id=account_id,
            is_default=body.is_default,
            source="admin",
            created_by=f"admin:{admin.user.id}",
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.account.bind",
                subject_type="account",
                subject_id=str(account_id),
                result="success",
                detail={"agent_id": body.agent_id, "created": created},
            ),
        )
        await repo.commit()
    return api_ok(
        {
            "account_id": account_id,
            "agent_id": body.agent_id,
            "is_default": binding.is_default,
            "created": created,
        }
    )


@router.delete("/accounts/{account_id}/bind")
async def admin_unbind_account(
    request: Request, account_id: int, agent_id: int, admin: _AdminWriteDep
):
    container = _container(request)
    async with container.repo_scope() as repo:
        await UnbindAccount(repo).execute(agent_id=agent_id, account_id=account_id)
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.account.unbind",
                subject_type="account",
                subject_id=str(account_id),
                result="success",
                detail={"agent_id": agent_id},
            ),
        )
        await repo.commit()
    return api_ok({"account_id": account_id, "agent_id": agent_id, "unbound": True})


# ------------------------------------------------------------------ 用户本金池


class AdminGrantCapitalBody(BaseModel):
    amount: Decimal = Field(..., gt=0)
    note: str = Field(..., min_length=1, max_length=200)


@router.get("/capital")
async def admin_list_capital(
    request: Request,
    admin: _AdminDep,
    q: str = Query("", description="按用户名筛选"),
):
    """全部用户本金池：总本金 / 池中可用 / 活跃个人账户数。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        rows = await ListUserCapitals(repo).execute(q)
    items = [
        {
            "principal_id": row.principal_id,
            "display_name": row.display_name,
            "total_capital": float(row.total_capital),
            "available_capital": float(row.available_capital),
            "allocated_capital": float(row.total_capital - row.available_capital),
            "active_accounts": row.active_accounts,
        }
        for row in rows
    ]
    return api_ok({"items": items, "count": len(items)})


@router.post("/capital/{principal_id}/grant")
async def admin_grant_capital(
    request: Request,
    principal_id: int,
    body: AdminGrantCapitalBody,
    admin: _AdminWriteDep,
):
    """给用户本金池充值（后续也用于「用户没本金找管理员申请」）。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        pool, transfer = await AdminGrantCapital(repo).execute(
            principal_id=principal_id,
            amount=body.amount,
            admin_id=admin.user.id,
            note=body.note,
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.capital.grant",
                subject_type="principal",
                subject_id=str(principal_id),
                result="success",
                detail={
                    "amount": str(transfer.amount),
                    "note": body.note,
                    "available_capital": str(pool.available_capital),
                },
            ),
        )
        await repo.commit()
    return api_ok(
        {
            "principal_id": principal_id,
            "total_capital": float(pool.total_capital),
            "available_capital": float(pool.available_capital),
            "transfer_id": transfer.id,
        }
    )
