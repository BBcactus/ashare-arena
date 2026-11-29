"""用户本金池接口：查看池、流水、新建账户并分配、追加/转出本金。

口径：真钱只在用户本金池，账户是下游。所有金额 Decimal，账户归属校验在 use case 里再做一次
（api 层先按「我的账户」过滤，保证别人的账户一律 404）。
"""
from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from app.core.config import settings
from app.identity.api.deps import AgentIdentityDep, UserDep
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import Conflict, Forbidden
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import to_beijing_iso
from app.trading.api.binding_routes import (
    _account_payload,
    _container,
    _owned_account,
    role_template_of,
)
from app.trading.application.capital import (
    AllocateCapital,
    DepositCapital,
    EnsureUserCapital,
    OpenPersonalAccount,
    WithdrawCapital,
    deposit_used_today,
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
    role_name: str | None = Field(
        None,
        max_length=64,
        description="角色模板名；给了就从 role.mandate 回填四档/打法/禁买（item 275）",
    )


class AmountBody(BaseModel):
    amount: Decimal = Field(..., gt=0)


class DepositBody(BaseModel):
    """自助模拟入账（模拟盘额度，不涉及真实资金）。"""

    amount: Decimal = Field(..., gt=0, description="本次模拟入账金额（元）")
    note: str = Field("", max_length=64, description="备注，留空记「模拟入账」")
    request_id: str | None = Field(
        None,
        max_length=64,
        description="幂等键；也接受 `Idempotency-Key` 头，头优先",
    )
    principal_id: UUID | None = Field(
        None,
        description="只做越权断言：与登录身份不一致回 403，正常调用不要传",
    )


def _pool_payload(pool, active_accounts: int, deposit_limits=None) -> dict[str, object]:
    payload: dict[str, object] = {
        "principal_id": pool.principal_id,
        "total_capital": float(pool.total_capital),
        "available_capital": float(pool.available_capital),
        "allocated_capital": float(pool.allocated_capital),
        # item 159：账户维度的口径写进返回，别让 agent 以为 active 数的是全部账户
        # （比赛户也是账户，但本金池只数个人户，见 docs/risk-control.md「多账户」）。
        "accounts": {
            "active": active_accounts,
            "limit": MAX_ACTIVE_ACCOUNTS,
            "counting": "source=personal",
        },
        "max_account_cash": float(MAX_ACCOUNT_CASH),
    }
    if deposit_limits is not None:
        payload["deposit_limits"] = deposit_limits
    return payload


async def _deposit_limits(repo, principal_id: UUID) -> dict[str, float]:
    """模拟入账额度（单次 / 每日 / 今日已用 / 今日剩余），供前端输入框提示。"""
    per_request = Decimal(str(settings.capital_deposit_max_per_request))
    per_day = Decimal(str(settings.capital_deposit_daily_limit))
    used = await deposit_used_today(repo, principal_id)
    return {
        "max_per_request": float(per_request),
        "daily_limit": float(per_day),
        "daily_used": float(used),
        "daily_remaining": float(max(Decimal("0.00"), per_day - used)),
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
                "accounts": {
                    "active": active,
                    "limit": MAX_ACTIVE_ACCOUNTS,
                    "counting": "source=personal",
                },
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
        limits = await _deposit_limits(repo, user.principal_id)
        await repo.commit()
    return api_ok(_pool_payload(pool, active, limits))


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


@router.post("/my/capital/deposit")
async def my_deposit_capital(user: UserDep, request: Request, body: DepositBody):
    """owner 给自己加模拟盘本金（模拟入账，不涉及真实资金）。

    口径：
    - 只进本金池（total 与 available 同步加），**不自动分配**到任何账户——
      账户资金仍必须显式走 `/my/accounts/{id}/allocate`；
    - 单次 / 每日上限来自配置（`CAPITAL_DEPOSIT_MAX_PER_REQUEST` / `CAPITAL_DEPOSIT_DAILY_LIMIT`），
      每日按北京时间自然日累计，超限回 422 且余额不变；
    - 幂等键取 `Idempotency-Key` 头或 body `request_id`，重复提交返回**同一笔**
      （`duplicate=true`），不会加两次；
    - 身份只认用户 JWT：apikey（agent）一律 403；body 里的 `principal_id`
      与登录身份不一致一律 403（只做越权断言，不参与取身份）。

    item 281 起**默认停用**（`CAPITAL_DEPOSIT_ENABLED=False`）：本金池不允许用户主动
    加钱，一律 403 `capital.deposit_disabled`；路由与用例保留，便于以后接 admin 申请流
    或恢复自助入账（改配置即可，不用改代码）。
    """
    if not settings.capital_deposit_enabled:
        raise Forbidden(
            "模拟入账已停用：本金池额度固定，不再支持自行加钱",
            code="capital.deposit_disabled",
        )
    if body.principal_id is not None and body.principal_id != user.principal_id:
        raise Forbidden("只能给自己的本金池模拟入账", code="capital.not_owner")
    idempotency_key = (
        request.headers.get("idempotency-key") or body.request_id or ""
    ).strip()

    container = _container(request)
    async with container.repo_scope() as repo:
        result = await DepositCapital(repo).execute(
            principal_id=user.principal_id,
            amount=body.amount,
            max_per_request=Decimal(str(settings.capital_deposit_max_per_request)),
            daily_limit=Decimal(str(settings.capital_deposit_daily_limit)),
            note=body.note,
            idempotency_key=idempotency_key or None,
        )
        pool, transfer = result.pool, result.transfer
        if not result.duplicate:
            await audit_record(
                repo.session,
                AuditRecord(
                    actor_type="owner",
                    actor_id=user.username,
                    action="my.capital.deposit",
                    subject_type="principal",
                    subject_id=str(user.principal_id),
                    result="success",
                    detail={
                        "amount": str(transfer.amount),
                        "total_before": str(pool.total_capital - transfer.amount),
                        "total_after": str(pool.total_capital),
                        "available_before": str(
                            transfer.pool_balance_after - transfer.amount
                        ),
                        "available_after": str(transfer.pool_balance_after),
                        "note": transfer.note,
                        "idempotency_key": idempotency_key or None,
                    },
                ),
            )
            await repo.commit()

    daily_remaining = max(
        Decimal("0.00"),
        Decimal(str(settings.capital_deposit_daily_limit)) - result.daily_used,
    )
    return api_ok(
        {
            "principal_id": user.principal_id,
            "transfer_id": transfer.id,
            "kind": str(transfer.kind),
            "amount": float(transfer.amount),
            "duplicate": result.duplicate,
            "note": transfer.note,
            "created_at": to_beijing_iso(transfer.created_at),
            "total_capital": float(pool.total_capital),
            "available_capital": float(pool.available_capital),
            "allocated_capital": float(pool.allocated_capital),
            "pool_balance_after": float(transfer.pool_balance_after),
            "limits": {
                "max_per_request": settings.capital_deposit_max_per_request,
                "daily_limit": settings.capital_deposit_daily_limit,
                "daily_used": float(result.daily_used),
                "daily_remaining": float(daily_remaining),
            },
        }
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
            role_template=await role_template_of(repo.session, body.role_name),
        )
    return api_ok(_account_payload(account, bound_agent_ids=[]))


@router.post("/my/accounts/{account_id}/allocate")
async def my_allocate_capital(
    user: UserDep, request: Request, account_id: UUID, body: AmountBody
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
    user: UserDep, request: Request, account_id: UUID, body: AmountBody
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
