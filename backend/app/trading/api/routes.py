"""trading REST 接口（前端「我的」栏用；MCP 工具在切片 D 由 agent 领域统一注册）。"""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from app.identity.api.deps import AgentIdentityDep
from app.identity.domain.models import AgentIdentity
from app.shared.events.domain.models import AccessLevel
from app.shared.events.infrastructure.access import SESSION_HEADER, access_of_session
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import Forbidden
from app.trading.application import orders as order_uc
from app.trading.application import portfolio as portfolio_uc
from app.trading.application.matching import roll_t1
from app.trading.domain.mandate import MandateLimits
from app.trading.infrastructure.container import TradingContainer

router = APIRouter(prefix="/api/v1", tags=["trading"])


def _container(request: Request) -> TradingContainer:
    return request.app.state.trading


async def _guard_session(request: Request) -> None:
    """held 会话不得开新仓（`docs/agent-listener.md` §6 防自激硬约束）。

    平台自动唤醒（event/schedule/agenda/风控告警）跑出来的 agent 只能「看 + 记 + 排」，
    下单前置直接拒；owner 显式指令（full）放行，仍走风控 7 项检查。
    """
    session_id = request.headers.get(SESSION_HEADER, "").strip()
    if not session_id:
        return
    access = await access_of_session(session_id)
    if access is AccessLevel.HELD:
        raise Forbidden(
            "平台自动唤醒（access=held）不能自主开仓；持仓调整请等 owner 显式指令，"
            "风控告警下只能撤单",
            code="risk.held_session_forbidden",
            detail={"session_id": session_id},
        )


class PlaceOrderBody(BaseModel):
    code: str = Field(..., description="6 位证券代码")
    side: str = Field(..., description="buy / sell")
    price: Decimal = Field(..., gt=0, description="限价（拦截线）")
    qty: int = Field(..., gt=0, description="申报数量（股）")
    reason: str = Field("", max_length=500, description="下单理由（审计用）")
    idempotency_key: str | None = Field(None, max_length=80)


class CancelOrderBody(BaseModel):
    reason: str = Field("", max_length=200)


@router.get("/portfolio/account")
async def get_account(request: Request, identity: AgentIdentityDep):
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await portfolio_uc.get_account(
            repo,
            container.market,
            container.settings,
            principal_id=identity.principal.id,
        )
    return api_ok(result.to_dict())


@router.get("/portfolio/position")
async def list_positions(request: Request, identity: AgentIdentityDep):
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await portfolio_uc.list_positions(
            repo,
            container.market,
            container.settings,
            principal_id=identity.principal.id,
        )
    return api_ok(result.to_dict())


@router.get("/portfolio/order")
async def list_orders(
    request: Request,
    identity: AgentIdentityDep,
    status: Annotated[
        list[str] | None, Query(description="submitted/partial/filled/cancelled")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
):
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await portfolio_uc.list_orders(
            repo,
            container.settings,
            statuses=status,
            limit=limit,
            principal_id=identity.principal.id,
        )
    return api_ok(result.to_dict())


@router.get("/portfolio/trade")
async def list_trades(
    request: Request,
    identity: AgentIdentityDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
):
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await portfolio_uc.list_trades(
            repo,
            container.settings,
            limit=limit,
            principal_id=identity.principal.id,
        )
    return api_ok(result.to_dict())


@router.get("/portfolio/ledger")
async def list_ledger(
    request: Request,
    identity: AgentIdentityDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
):
    container = _container(request)
    async with container.repo_scope() as repo:
        account = await order_uc.resolve_account(
            repo, container.settings, identity.principal.id
        )
        entries = await repo.list_ledger(account.id, limit=limit)
    return api_ok({"entries": [e.to_payload() for e in entries], "account_id": account.id})


@router.get("/order/{order_id}")
async def get_order(request: Request, order_id: int):
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await portfolio_uc.get_order(repo, container.settings, order_id)
    return api_ok(result.to_dict())


@router.post("/order")
async def place_order(request: Request, body: PlaceOrderBody, identity: AgentIdentityDep):
    await _guard_session(request)
    container = _container(request)
    cmd = order_uc.PlaceOrderCommand(
        code=body.code,
        side=body.side,
        price=body.price,
        qty=body.qty,
        reason=body.reason,
        idempotency_key=body.idempotency_key,
    )
    async with container.repo_scope() as repo:
        result = await order_uc.place_order(
            repo,
            container.market,
            container.settings,
            cmd,
            principal_id=identity.principal.id,
            mandate=_mandate_of(identity),
        )
    return api_ok(result.to_dict())


def _mandate_of(identity: AgentIdentity) -> MandateLimits:
    """mandate 只能来自认证后的身份，**不看请求体里的 agent_id**（那个可伪造）。"""
    mandate = identity.agent.mandate
    return MandateLimits(
        max_position_pct=Decimal(str(mandate.max_position_pct)),
        max_gross_pct=Decimal(str(mandate.max_gross_pct)),
        max_daily_loss_pct=Decimal(str(mandate.max_daily_loss_pct)),
        max_trades_per_day=int(mandate.max_trades_per_day),
    )


@router.post("/order/{order_id}/cancel")
async def cancel_order(request: Request, order_id: int, body: CancelOrderBody | None = None):
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await order_uc.cancel_order(
            repo, container.settings, order_id, reason=(body.reason if body else "")
        )
    return api_ok(result.to_dict())


@router.post("/trading/roll-t1")
async def trigger_roll_t1(request: Request):
    """手动补跑 T+1 解锁（运维/演示用；幂等，已跑过返回空）。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        results = await roll_t1(
            repo,
            calendar=container.matcher._calendar,
            force_session=container.settings.matcher_force_session,
        )
    return api_ok({"results": results})
