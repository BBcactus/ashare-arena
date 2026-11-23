"""用户本金池接口：查看池、流水、新建账户并分配、追加/转出本金。

口径：真钱只在用户本金池，账户是下游。所有金额 Decimal，账户归属校验在 use case 里再做一次
（api 层先按「我的账户」过滤，保证别人的账户一律 404）。
"""
from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from app.identity.api.deps import AgentIdentityDep, UserDep
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import Conflict
from app.shared.kernel.query import reject_unknown_query_params
from app.trading.api.binding_routes import (
    _account_payload,
    _container,
    _owned_account,
)
from app.trading.application.capital import (
    AllocateCapital,
    EnsureUserCapital,
    OpenPersonalAccount,
    WithdrawCapital,
)
from app.trading.domain.capital import MAX_ACCOUNT_CASH, MAX_ACTIVE_ACCOUNTS

router = APIRouter(
    prefix="/api/v1", tags=["capital"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)


class OpenAccountBody(BaseModel):
    name: str = Field("", max_length=32, description="账户显示名，留空自动取「账户 #id」")
    amount: Decimal = Field(..., gt=0, description="从本金池分配给该账户的金额")


class AmountBody(BaseModel):
    amount: Decimal = Field(..., gt=0)


def _pool_payload(pool, active_accounts: int) -> dict[str, object]:
    return {
        "principal_id": pool.principal_id,
        "total_capital": float(pool.total_capital),
        "available_capital": float(pool.available_capital),
        "allocated_capital": float(pool.allocated_capital),
        "accounts": {"active": active_accounts, "limit": MAX_ACTIVE_ACCOUNTS},
        "max_account_cash": float(MAX_ACCOUNT_CASH),
    }


def _transfer_payload(record) -> dict[str, object]:
    return {
        "transfer_id": record.id,
        "principal_id": record.principal_id,
        "account_id": record.account_id,
        "kind": str(record.kind),
        "amount": float(record.amount),
        "pool_balance_after": float(record.pool_balance_after),
        "account_balance_after": (
            float(record.account_balance_after)
            if record.account_balance_after is not None
            else None
        ),
        "note": record.note,
        "operator": record.operator,
        "created_at": record.created_at,
    }


@router.get("/agent/capital")
async def agent_capital(identity: AgentIdentityDep, request: Request):
    """agent 用自己的 apikey 读「我的本金」（item 132）。

    资金池按**用户 principal** 记账，agent 的 principal 只是执行身份：这里先把 agent
    映射回 owner 用户 principal 再读池（`resolve_user_principal`），**只读不建池**——
    读接口不写库。还没有池的 agent 拿到 `has_pool=false` 与 0 值，而不是被静默建出
    一个 100 万的池；平台公共 agent（没有 `owner_user_id`）没有可读的池，回 409
    `capital.no_owner`，让它去找 owner 绑定，而不是显示一份看起来正常的假数据。

    写操作（allocate / withdraw）仍只走 `/my/*`（owner JWT），agent 不能挪本金。
    """
    container = _container(request)
    async with container.repo_scope() as repo:
        owner_principal = await repo.resolve_user_principal(identity.principal.id)
        if owner_principal is None:
            raise Conflict(
                "这个 agent 还没有归属用户，无法读本金池；先让 owner 在「我的 Agent」里绑定",
                code="capital.no_owner",
            )
        pool = await repo.get_user_capital(owner_principal)
        active = await repo.count_active_personal_accounts(owner_principal)
    if pool is None:
        return api_ok(
            {
                "agent_id": identity.agent.id,
                "principal_id": owner_principal,
                "has_pool": False,
                "total_capital": 0.0,
                "available_capital": 0.0,
                "allocated_capital": 0.0,
                "accounts": {"active": active, "limit": MAX_ACTIVE_ACCOUNTS},
                "max_account_cash": float(MAX_ACCOUNT_CASH),
            }
        )
    return api_ok(
        {"agent_id": identity.agent.id, "has_pool": True, **_pool_payload(pool, active)}
    )


@router.get("/my/capital")
async def my_capital(user: UserDep, request: Request):
    container = _container(request)
    async with container.repo_scope() as repo:
        pool = await EnsureUserCapital(repo).execute(user.principal_id)
        active = await repo.count_active_personal_accounts(user.principal_id)
        await repo.commit()
    return api_ok(_pool_payload(pool, active))


@router.get("/my/capital/transfers")
async def my_capital_transfers(
    user: UserDep,
    request: Request,
    limit: int = Query(50, ge=1, le=200),
):
    container = _container(request)
    async with container.repo_scope() as repo:
        items = await repo.list_capital_transfers(user.principal_id, limit=limit)
    return api_ok(
        {"items": [_transfer_payload(item) for item in items], "count": len(items)}
    )


@router.post("/my/accounts")
async def my_open_account(user: UserDep, request: Request, body: OpenAccountBody):
    """新建个人账户并从本金池分配初始资金。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        account, _ = await OpenPersonalAccount(repo).execute(
            principal_id=user.principal_id,
            name=body.name,
            amount=body.amount,
        )
    return api_ok(_account_payload(account, bound_agent_ids=[]))


@router.post("/my/accounts/{account_id}/allocate")
async def my_allocate_capital(
    user: UserDep, request: Request, account_id: int, body: AmountBody
):
    container = _container(request)
    async with container.repo_scope() as repo:
        await _owned_account(repo, repo.session, user, account_id)
        _, account = await AllocateCapital(repo).execute(
            principal_id=user.principal_id,
            account_id=account_id,
            amount=body.amount,
        )
        bindings = await repo.list_bindings_by_account(account_id)
    return api_ok(
        _account_payload(account, bound_agent_ids=[b.agent_id for b in bindings])
    )


@router.post("/my/accounts/{account_id}/withdraw")
async def my_withdraw_capital(
    user: UserDep, request: Request, account_id: int, body: AmountBody
):
    container = _container(request)
    async with container.repo_scope() as repo:
        await _owned_account(repo, repo.session, user, account_id)
        _, account = await WithdrawCapital(repo).execute(
            principal_id=user.principal_id,
            account_id=account_id,
            amount=body.amount,
        )
        bindings = await repo.list_bindings_by_account(account_id)
    return api_ok(
        _account_payload(account, bound_agent_ids=[b.agent_id for b in bindings])
    )
