"""用户通道的账户与绑定管理：agent 与股票账户**分开管理**。

口径（用户 2026-11-21 定，替代 2026-11-20 的共账户版本）：
1. agent 与账户各自独立管理：agent 可绑 0..n 个账户，**一个账户最多绑 1 个 agent**，也可不绑；
2. 账户所有权 = `capital_account.principal_id` 属于当前用户或其名下 agent；
3. 有交易记录的账户只能归档、不能删除（`DeleteAccount` 会数记录后拒删）；
4. 归档账户退出下单解析（`orders.resolve_account` 只看未归档）与汇总，历史全保留。
"""

from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from app.identity.api.deps import UserDep
from app.identity.application.users import ListMyAgents
from app.identity.domain.models import Agent
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import NotFound
from app.trading.application.binding import (
    ArchiveAccount,
    BindAccount,
    CreateAccount,
    DeleteAccount,
    ListAgentAccounts,
    RenameAccount,
    RestoreAccount,
    SetDefaultAccount,
    UnbindAccount,
)
from app.trading.application.portfolio import _quote_map

router = APIRouter(prefix="/api/v1", tags=["trading"])

_CENT = Decimal("0.01")


class CreateAccountBody(BaseModel):
    name: str = Field("", max_length=32, description="账户显示名，留空自动取「账户 #id」")
    initial_capital: float = Field(1_000_000.0, gt=0, le=1_000_000_000)


class RenameAccountBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=32)


class BindBody(BaseModel):
    account_id: int = Field(..., ge=1)
    is_default: bool = False


def _container(request: Request):
    return request.app.state.trading


async def _own_agents(session, user) -> list[Agent]:
    return await ListMyAgents(SqlIdentityRepository(session)).execute(user.user.id)


async def _my_principals(session, user) -> set[int]:
    """「我的账户」覆盖的 principal：用户本人 + 名下每个 agent 各自的 principal。"""
    principals = {user.principal_id}
    for agent in await _own_agents(session, user):
        principals.add(agent.principal_id)
    return principals


async def _owned_agent(session, user, agent_id: int) -> Agent:
    for agent in await _own_agents(session, user):
        if agent.id == agent_id:
            return agent
    raise NotFound("agent 不存在", code="agent.not_owned")


async def _owned_account(repo, session, user, account_id: int):
    account = await repo.get_account(account_id)
    if account is None or account.principal_id not in await _my_principals(session, user):
        # 与「不存在」同码：不暴露别人账户是否存在
        raise NotFound("账户不存在", code="account.not_found")
    return account


def _account_payload(
    account,
    *,
    bound_agent_ids: list[int] | None = None,
    market_value: Decimal | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "account_id": account.id,
        "name": account.name,
        "principal_id": account.principal_id,
        "source": account.source,
        "currency": account.currency,
        "initial_capital": float(account.initial_capital),
        "cash": float(account.cash),
        "available_cash": float(account.available_cash),
        "archived_at": account.archived_at,
        "archived": account.archived,
    }
    if bound_agent_ids is not None:
        payload["bound_agent_ids"] = bound_agent_ids
        # 「一账户一 agent」后这是 0 或 1 个，前端按单值用更方便
        payload["bound_agent_id"] = bound_agent_ids[0] if bound_agent_ids else None
    if market_value is not None:
        equity = (account.cash + market_value).quantize(_CENT)
        payload["market_value"] = float(market_value)
        payload["equity"] = float(equity)
        payload["total_pnl"] = float((equity - account.initial_capital).quantize(_CENT))
    return payload


# --------------------------------------------------------------------- 汇总


@router.get("/my/overview")
async def my_overview(user: UserDep, request: Request):
    """「我的」页顶部汇总：agent 数、账户数、总权益与收益。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        agents = await _own_agents(repo.session, user)
        principals = {user.principal_id} | {a.principal_id for a in agents}

        accounts = []
        for principal_id in sorted(principals):
            accounts.extend(
                await repo.list_accounts_by_principal(principal_id, include_archived=True)
            )
        active = [a for a in accounts if not a.archived]

        # 一次取全部持仓再批量要行情，避免每个账户打一次行情接口
        holdings: dict[int, list] = {}
        codes: set[str] = set()
        for account in active:
            positions = await repo.list_positions(account.id)
            holdings[account.id] = positions
            codes.update(p.code for p in positions)
        quotes, missing = await _quote_map(container.market, sorted(codes))

        cash = Decimal("0.00")
        market_value = Decimal("0.00")
        initial = Decimal("0.00")
        day_start_total = Decimal("0.00")
        day_start_complete = True
        bound_agent_ids: set[int] = set()
        unbound = 0
        for account in active:
            cash += account.cash
            initial += account.initial_capital
            for position in holdings.get(account.id, []):
                quote = quotes.get(position.code)
                price = quote.price if quote is not None else position.last_price
                market_value += (position.qty * price).quantize(_CENT)
            bindings = await repo.list_bindings_by_account(account.id)
            if bindings:
                bound_agent_ids.update(b.agent_id for b in bindings)
            else:
                unbound += 1
            if account.day_start_equity is None:
                # 基准权益没记过就不能假装今日盈亏是 0（缺数据写 gap）
                day_start_complete = False
            else:
                day_start_total += account.day_start_equity

        equity = (cash + market_value).quantize(_CENT)
        total_pnl = (equity - initial).quantize(_CENT)
        facts: dict[str, object] = {
            "agents": {
                "total": len(agents),
                "bound": len({a.id for a in agents if a.id in bound_agent_ids}),
                "unbound": len({a.id for a in agents if a.id not in bound_agent_ids}),
            },
            "accounts": {
                "total": len(accounts),
                "active": len(active),
                "archived": len(accounts) - len(active),
                "unbound": unbound,
            },
            "cash": float(cash.quantize(_CENT)),
            "market_value": float(market_value),
            "equity": float(equity),
            "initial_capital": float(initial.quantize(_CENT)),
            "total_pnl": float(total_pnl),
            "total_pnl_pct": (
                float((total_pnl / initial * 100).quantize(_CENT)) if initial > 0 else None
            ),
            "today_pnl": (
                float((equity - day_start_total).quantize(_CENT))
                if day_start_complete and day_start_total > 0
                else None
            ),
        }
    # REST 统一 {code,message,data}，缺数据的 gap 放进 data.evidence 里（MCP 才用顶层 gap）
    facts["evidence"] = "权益 = 现金 + 持仓市值（按最新行情重估）；收益相对账户本金"
    facts["gaps"] = [f"{code}:quote.missing" for code in missing]
    return api_ok(facts)


# --------------------------------------------------------------------- 账户


@router.get("/my/accounts")
async def my_accounts(
    user: UserDep,
    request: Request,
    include_archived: bool = Query(False, description="是否带出已归档账户"),
):
    """我的账户（含名下 agent 的账户），带「已授权给哪个 agent」。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        principals = await _my_principals(repo.session, user)
        items = []
        for principal_id in sorted(principals):
            for account in await repo.list_accounts_by_principal(
                principal_id, include_archived=include_archived
            ):
                bindings = await repo.list_bindings_by_account(account.id)
                items.append(
                    _account_payload(
                        account, bound_agent_ids=[b.agent_id for b in bindings]
                    )
                )
    # 在用账户排前面，归档的沉底
    items.sort(key=lambda item: (bool(item["archived"]), item["account_id"]))
    return api_ok({"items": items, "count": len(items)})


@router.post("/my/accounts")
async def create_my_account(user: UserDep, request: Request, body: CreateAccountBody):
    container = _container(request)
    async with container.repo_scope() as repo:
        account = await CreateAccount(repo).execute(
            principal_id=user.principal_id,
            initial_capital=Decimal(str(body.initial_capital)),
            name=body.name,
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
                detail={
                    "name": account.name,
                    "initial_capital": str(account.initial_capital),
                },
            ),
        )
        await repo.commit()
    return api_ok(_account_payload(account, bound_agent_ids=[]))


@router.get("/my/accounts/{account_id}")
async def get_my_account(user: UserDep, request: Request, account_id: int):
    """账户详情：基础字段 + 市值/权益/盈亏 + 绑定的 agent + 记录条数。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        account = await _owned_account(repo, repo.session, user, account_id)
        bindings = await repo.list_bindings_by_account(account.id)
        positions = await repo.list_positions(account.id)
        quotes, missing = await _quote_map(
            container.market, sorted({p.code for p in positions})
        )
        market_value = Decimal("0.00")
        for position in positions:
            quote = quotes.get(position.code)
            price = quote.price if quote is not None else position.last_price
            market_value += (position.qty * price).quantize(_CENT)
        counts = await repo.count_account_activity(account.id)
        payload = _account_payload(
            account,
            bound_agent_ids=[b.agent_id for b in bindings],
            market_value=market_value,
        )
        payload["activity"] = counts
        payload["position_count"] = len(positions)
        payload["gaps"] = [f"{code}:quote.missing" for code in missing]
    return api_ok(payload)


@router.patch("/my/accounts/{account_id}")
async def rename_my_account(
    user: UserDep, request: Request, account_id: int, body: RenameAccountBody
):
    container = _container(request)
    async with container.repo_scope() as repo:
        await _owned_account(repo, repo.session, user, account_id)
        account = await RenameAccount(repo).execute(account_id=account_id, name=body.name)
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="human",
                actor_id=user.username,
                action="my.account.rename",
                subject_type="account",
                subject_id=str(account_id),
                result="success",
                detail={"name": account.name},
            ),
        )
        await repo.commit()
        bindings = await repo.list_bindings_by_account(account_id)
    return api_ok(_account_payload(account, bound_agent_ids=[b.agent_id for b in bindings]))


@router.post("/my/accounts/{account_id}/archive")
async def archive_my_account(user: UserDep, request: Request, account_id: int):
    """归档：撤掉所有绑定，账户退出下单与汇总，记录全留着。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        await _owned_account(repo, repo.session, user, account_id)
        account = await ArchiveAccount(repo).execute(account_id=account_id)
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="human",
                actor_id=user.username,
                action="my.account.archive",
                subject_type="account",
                subject_id=str(account_id),
                result="success",
            ),
        )
        await repo.commit()
    return api_ok(_account_payload(account, bound_agent_ids=[]))


@router.post("/my/accounts/{account_id}/unarchive")
async def unarchive_my_account(user: UserDep, request: Request, account_id: int):
    """取消归档（误操作救回）；不自动恢复旧绑定，agent 要重新绑。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        await _owned_account(repo, repo.session, user, account_id)
        account = await RestoreAccount(repo).execute(account_id=account_id)
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="human",
                actor_id=user.username,
                action="my.account.unarchive",
                subject_type="account",
                subject_id=str(account_id),
                result="success",
            ),
        )
        await repo.commit()
    return api_ok(_account_payload(account, bound_agent_ids=[]))


@router.delete("/my/accounts/{account_id}")
async def delete_my_account(user: UserDep, request: Request, account_id: int):
    """只有「干净账户」能删；有委托/成交/流水/持仓的一律 409 让用户去归档。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        await _owned_account(repo, repo.session, user, account_id)
        counts = await DeleteAccount(repo).execute(account_id=account_id)
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="human",
                actor_id=user.username,
                action="my.account.delete",
                subject_type="account",
                subject_id=str(account_id),
                result="success",
                detail=counts,
            ),
        )
        await repo.commit()
    return api_ok({"account_id": account_id, "deleted": True})


# ----------------------------------------------------------- agent ↔ 账户绑定


@router.get("/my/agents/{agent_id}/accounts")
async def my_agent_accounts(user: UserDep, request: Request, agent_id: int):
    """某个 agent 绑了哪些账户（带市值/权益，前端直接算「它管着多少钱」）。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        await _owned_agent(repo.session, user, agent_id)
        pairs = await ListAgentAccounts(repo).execute(agent_id)
        holdings: dict[int, list] = {}
        codes: set[str] = set()
        for _, account in pairs:
            positions = await repo.list_positions(account.id)
            holdings[account.id] = positions
            codes.update(p.code for p in positions)
        quotes, _missing = await _quote_map(container.market, sorted(codes))
    items = []
    for binding, account in pairs:
        market_value = Decimal("0.00")
        for position in holdings.get(account.id, []):
            quote = quotes.get(position.code)
            price = quote.price if quote is not None else position.last_price
            market_value += (position.qty * price).quantize(_CENT)
        items.append(
            {
                **binding.to_payload(),
                **_account_payload(account, market_value=market_value),
            }
        )
    return api_ok({"items": items, "count": len(items)})


@router.post("/my/agents/{agent_id}/accounts")
async def bind_my_account(
    user: UserDep, request: Request, agent_id: int, body: BindBody
):
    container = _container(request)
    async with container.repo_scope() as repo:
        agent = await _owned_agent(repo.session, user, agent_id)
        account = await repo.get_account(body.account_id)
        allowed = {user.principal_id, agent.principal_id}
        if account is None or account.principal_id not in allowed:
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
    return api_ok({**binding.to_payload(), "created": created, "warnings": warnings})


@router.delete("/my/agents/{agent_id}/accounts/{account_id}")
async def unbind_my_account(
    user: UserDep, request: Request, agent_id: int, account_id: int
):
    container = _container(request)
    async with container.repo_scope() as repo:
        await _owned_agent(repo.session, user, agent_id)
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
    container = _container(request)
    async with container.repo_scope() as repo:
        await _owned_agent(repo.session, user, agent_id)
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
