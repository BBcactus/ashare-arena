"""管理后台：资本账户管理（`docs/admin-console.md` §3.6）。

个人账户不再由用户在前端创建/改名/归档，统一由管理员在这里操作；
用户侧只保留只读浏览（`/my/accounts`）。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.query import reject_unknown_query_params
from app.trading.api.binding_routes import _account_payload, _container, role_template_of
from app.trading.application import portfolio as portfolio_uc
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
from app.trading.domain.account_rules import MANDATE_FIELDS, update_account_rules

router = APIRouter(
    prefix="/api/v1/admin", tags=["admin-account"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)
_AdminDep = Annotated[AdminPrincipal, Depends(require_admin("account:account:read"))]
_AdminWriteDep = Annotated[AdminPrincipal, Depends(require_admin("account:account:write"))]
_AgentReadDep = Annotated[AdminPrincipal, Depends(require_admin("agent:agent:read"))]


def _is_contest_account(account) -> bool:
    """比赛账户判据（与 owner 端规则入口同口径）：`contest_id` 非空或 `source='contest'`。

    三个管理端写入口（改规则 / 归档 / 解档）与删除共用同一个判据——过去改规则按
    `source or contest_id`、归档按 `is_contest`（仅 contest_id），`source='contest'`
    而 `contest_id` 为空的历史行会出现「改规则被拦、归档放行」的分叉（PR #312 评审 P2-4）。
    """
    return account.contest_id is not None or account.source == "contest"


class AdminCreateAccountBody(BaseModel):
    principal_id: UUID = Field(...)
    name: str = Field("", max_length=32)
    initial_capital: float = Field(1_000_000.0, gt=0, le=1_000_000_000)
    role_name: str | None = Field(
        None, max_length=64, description="角色模板名；给了就从 role.mandate 回填账户规则"
    )


class AdminRenameAccountBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=32)


class AdminAccountRulesBody(BaseModel):
    """全部可选：传了就改、没传不动。`allowed_boards` 支持 `"all"` 或板块数组。"""

    max_position_pct: Decimal | None = Field(None, gt=0, le=1)
    max_gross_pct: Decimal | None = Field(None, gt=0, le=1)
    max_daily_loss_pct: Decimal | None = Field(None, gt=0, le=1)
    max_trades_per_day: int | None = Field(None, ge=0, le=1000)
    allowed_boards: list[str] | str | None = None
    allowed_playbooks: list[str] | None = None
    forbidden: list[str] | None = None


class AdminBindBody(BaseModel):
    agent_id: UUID = Field(...)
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
    principal_id: UUID | None = None,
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
            role_template=await role_template_of(repo.session, body.role_name),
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
    request: Request, account_id: UUID, body: AdminRenameAccountBody, admin: _AdminWriteDep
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


@router.patch("/accounts/{account_id}/rules")
async def admin_update_account_rules(
    request: Request,
    account_id: UUID,
    body: AdminAccountRulesBody,
    admin: _AdminWriteDep,
):
    """改账户交易规则（四档 / 板块 / 打法白名单 / 禁买）。

    发布后「一键放开存量账户板块」的入口（item 275 S3）：只改传了的字段，
    没传的保持现状；写 account 行 + `admin.account.rules` 审计。
    """
    if not body.model_fields_set:
        raise InvalidArgument("没有要修改的字段", code="account.no_rules_change")
    container = _container(request)
    async with container.repo_scope() as repo:
        # 锁内列读（roadmap #20①）：本入口只改规则，但 `save_account` 按调用方对象
        # 回写多列；`get_account` 命中身份映射时是旧快照，会覆盖并发入金/结算。
        account = await repo.get_account_for_update(account_id)
        if account is None:
            raise NotFound(f"账户 {account_id} 不存在", code="account.not_found")
        if _is_contest_account(account):
            # 比赛账户的规则是报名时从赛制参数快照下来的（`contest.params.account_rules`），
            # 赛后由赛制/收口统一决定；管理端单独改单个比赛账户会绕开「同赛规则不分叉」
            # 的不变量（roadmap #30 / PR #310 评审 P3-6）。与 owner 端 `/my/accounts/{id}/rules`
            # 同一错误码（`account.contest_rules`），两个入口口径一致。
            raise InvalidArgument(
                "比赛账户的交易规则由赛制指定", code="account.contest_rules"
            )
        before = account.rules.to_payload()
        mandate = {
            name: getattr(body, name)
            for name in MANDATE_FIELDS
            if getattr(body, name) is not None
        }
        account.rules = update_account_rules(
            account.rules,
            mandate=mandate or None,
            allowed_boards=body.allowed_boards,
            allowed_playbooks=body.allowed_playbooks,
            forbidden=body.forbidden,
        )
        await repo.save_account(account)
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.account.rules",
                subject_type="account",
                subject_id=str(account_id),
                result="success",
                detail={"before": before, "after": account.rules.to_payload()},
            ),
        )
        await repo.commit()
        bindings = await repo.list_bindings_by_account(account_id)
    return api_ok(_account_payload(account, bound_agent_ids=[b.agent_id for b in bindings]))


@router.post("/accounts/{account_id}/archive")
async def admin_archive_account(request: Request, account_id: UUID, admin: _AdminWriteDep):
    container = _container(request)
    async with container.repo_scope() as repo:
        target = await repo.get_account(account_id)
        if target is None:
            raise NotFound(f"账户 {account_id} 不存在", code="account.not_found")
        if _is_contest_account(target):
            # 比赛账户赛期内由赛制锁定，赛后由 `release_contest_account` 统一收口归档。
            # 管理端单独归档一个 ACTIVE 报名的比赛账户，账户清零但报名仍 ACTIVE，
            # 榜单/爆仓会按清零净值当 -100% 爆仓（审计 P2-12 / roadmap #29）。与 owner 端
            # 自助归档同一口径（`account.contest_locked` 409）。
            raise Conflict(
                "比赛账户不能在赛期内归档，赛后由系统统一收口",
                code="account.contest_locked",
                detail={"contest_id": str(target.contest_id)},
            )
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
async def admin_unarchive_account(request: Request, account_id: UUID, admin: _AdminWriteDep):
    container = _container(request)
    async with container.repo_scope() as repo:
        target = await repo.get_account(account_id)
        if target is None:
            raise NotFound(f"账户 {account_id} 不存在", code="account.not_found")
        if _is_contest_account(target):
            # 比赛账户不参与人工解档（roadmap #29 / PR #310 评审 P3-2）：赛后的比赛账户由
            # `release_contest_account` 收口归档，「归档后无法再报名」这条结论才成立
            # （`uq_capital_account_contest_agent` 含已归档行，解档也救不回重试报名，
            # 只会让一个 0 现金账户被误当成可复用）。与归档同一错误码。
            raise Conflict(
                "比赛账户不能由管理端解档，赛后由系统统一收口",
                code="account.contest_locked",
                detail={"contest_id": str(target.contest_id)},
            )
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
async def admin_delete_account(request: Request, account_id: UUID, admin: _AdminWriteDep):
    container = _container(request)
    async with container.repo_scope() as repo:
        target = await repo.get_account(account_id)
        if target is None:
            raise NotFound(f"账户 {account_id} 不存在", code="account.not_found")
        if _is_contest_account(target):
            # 比赛账户不参与人工删除（PR #312 评审 P2-5 / roadmap #29）：owner 端
            # `DeletePersonalAccount` 早已拒绝，管理端过去没设闸门——「建户但从未注资」的
            # 比赛账户可被物理删除，`uq_capital_account_contest_agent` 让路后
            # 「归档后无法再报名」的结论在这条路径上就不成立。与归档/解档同一错误码。
            raise Conflict(
                "比赛账户不能由管理端删除，赛后由系统统一收口",
                code="account.contest_locked",
                detail={"contest_id": str(target.contest_id)},
            )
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
    request: Request, account_id: UUID, body: AdminBindBody, admin: _AdminWriteDep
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
    request: Request, account_id: UUID, agent_id: UUID, admin: _AdminWriteDep
):
    """管理员强制解绑：比赛账户同样放行（item 378「系统动作不受限」）。

    用户通道（`DELETE /my/agents/{agent_id}/accounts/{account_id}`）会被
    `account.contest_locked` 拒掉，这条是唯一的人工处置出口，所以必须 `by_system=True`。
    """
    container = _container(request)
    async with container.repo_scope() as repo:
        await UnbindAccount(repo).execute(
            agent_id=agent_id, account_id=account_id, by_system=True
        )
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


# ------------------------------------------------------------------ 账户交易明细


async def _admin_target_account(repo, account_id: UUID):
    """后台按账户 id 直接取户：admin 不受绑定关系约束，只看账户是否存在。"""
    account = await repo.get_account(account_id)
    if account is None:
        raise NotFound("账户不存在", code="account.not_found")
    return account


@router.get("/accounts/{account_id}/positions")
async def admin_account_positions(request: Request, account_id: UUID, admin: _AdminDep):
    """任一账户的持仓（实时行情重估 + 触发单保护数量），只读。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        account = await _admin_target_account(repo, account_id)
        result = await portfolio_uc.list_positions(
            repo, container.market, container.settings, account=account
        )
    return api_ok(result.to_dict())


@router.get("/accounts/{account_id}/orders")
async def admin_account_orders(
    request: Request,
    account_id: UUID,
    admin: _AdminDep,
    status: Annotated[
        list[str] | None, Query(description="submitted/partial/filled/cancelled/expired")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
):
    """任一账户的委托，只读。"""
    from app.trading.domain.models import OrderStatus

    unknown = [s for s in status or [] if s not in {item.value for item in OrderStatus}]
    if unknown:
        raise InvalidArgument(
            f"未知委托状态：{', '.join(unknown)}",
            code="order.status_invalid",
            detail={"allowed": [item.value for item in OrderStatus]},
        )
    container = _container(request)
    async with container.repo_scope() as repo:
        account = await _admin_target_account(repo, account_id)
        result = await portfolio_uc.list_orders(
            repo,
            container.settings,
            account=account,
            statuses=status,
            limit=limit,
        )
    return api_ok(result.to_dict())


@router.get("/accounts/{account_id}/triggers")
async def admin_account_triggers(
    request: Request,
    account_id: UUID,
    admin: _AdminDep,
    status: Annotated[
        list[str] | None,
        Query(
            description="pending_fill/armed/paused/firing/child_live/filled/cancelled/expired/rejected"
        ),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
):
    """任一账户的条件单/保护单，只读（撤销走 agent 通道，后台不做代撤）。"""
    from app.trading.domain.trigger import TriggerStatus

    unknown = [s for s in status or [] if s not in {item.value for item in TriggerStatus}]
    if unknown:
        raise InvalidArgument(
            f"未知触发单状态：{', '.join(unknown)}",
            code="trigger.status_invalid",
            detail={"allowed": [item.value for item in TriggerStatus]},
        )
    container = _container(request)
    async with container.repo_scope() as repo:
        account = await _admin_target_account(repo, account_id)
        result = await portfolio_uc.list_triggers(
            repo,
            container.settings,
            account=account,
            statuses=status,
            limit=limit,
        )
    return api_ok(result.to_dict())


@router.get("/accounts/{account_id}/trades")
async def admin_account_trades(
    request: Request,
    account_id: UUID,
    admin: _AdminDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
):
    """任一账户的成交，只读。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        account = await _admin_target_account(repo, account_id)
        result = await portfolio_uc.list_trades(
            repo, container.settings, account=account, limit=limit
        )
    return api_ok(result.to_dict())


@router.get("/accounts/{account_id}/ledger")
async def admin_account_ledger(
    request: Request,
    account_id: UUID,
    admin: _AdminDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
):
    """任一账户的资金流水，只读（与 `/portfolio/ledger` 同口径）。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        account = await _admin_target_account(repo, account_id)
        entries = await repo.list_ledger(account.id, limit=limit)
    return api_ok(
        {
            "entries": [e.to_payload() for e in entries],
            "account_id": account.id,
            "account_name": account.name,
        }
    )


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
    principal_id: UUID,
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
