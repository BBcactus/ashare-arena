"""trading REST 接口（前端「我的」栏用；MCP 工具在切片 D 由 agent 领域统一注册）。"""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field, field_validator

from app.identity.api.deps import AgentIdentityDep, OwnerDep, OwnerOrServiceDep
from app.identity.domain.models import AgentIdentity
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.domain.models import AccessLevel
from app.shared.events.infrastructure.access import (
    SESSION_HEADER,
    access_of_session,
    batch_order_key_required,
)
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.query import reject_unknown_query_params
from app.trading.application import breaker as breaker_uc
from app.trading.application import kill_switch as kill_switch_uc
from app.trading.application import orders as order_uc
from app.trading.application import portfolio as portfolio_uc
from app.trading.application.matching import roll_t1
from app.trading.domain.breaker import BreakerStatus
from app.trading.domain.scope import ReadScope
from app.trading.infrastructure.container import TradingContainer

router = APIRouter(
    prefix="/api/v1", tags=["trading"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

#: 读路径的账户范围（S6）：`self` 只本 agent 绑定的账户；`owner` 额外可读同 owner 下
#: 其他 agent 的账户（只读，写路径不认这个参数，见 `orders.resolve_account`）。
ScopeParam = Annotated[
    ReadScope,
    Query(
        description=(
            "读取范围：self（默认，只本 agent 绑定的账户）/ "
            "owner（读取同 owner 下其他 agent 的数据，只读，写操作不受影响）"
        )
    ),
]

def _as_items(result) -> dict:
    """统一口径：`fact` 一律 `{items, count}`（此前持仓/委托/成交返回裸数组）。"""
    payload = result.to_dict()
    fact = payload.get("fact")
    if isinstance(fact, list):
        payload["fact"] = {"items": fact, "count": len(fact)}
    return payload



def _container(request: Request) -> TradingContainer:
    return request.app.state.trading


async def _session_access(request: Request, identity: AgentIdentity) -> tuple[AccessLevel, str]:
    """当次会话授权：`held` = 平台唤醒后自主，`full` = owner 指令（item 129）。

    判据分两段，顺序不能反：

    1. **会话头属实**：按会话回查到的 run 授权（`human:*`/owner 来源 = full，平台事件 =
       held）。「属实」= 这条 run 属于**当前 agent** 且**还在跑**（item 138）：会话号是
       `wake:{id}` 可枚举，光凭「查得到」就授 full 等于把别人的 owner 指令借来用，
       `shared.events.infrastructure.access` 里说明了具体怎么被绕。
    2. **会话头不作数**（没带 / 查不到 / 不是这个 agent 的 / run 已收尾）：只有
       **owner 身份**（用户 JWT，或本地 dev 无凭证兜底）按 full 走；**agent 的 apikey
       一律 held**。这条是 fail-closed 的关键：此前没有会话头即 full，agent 拿 apikey
       直连 REST（绕开 MCP 的会话头注入）就能无限下单，每日自主额度形同虚设。身份是
       凭证带出来的，不是请求头自愿声明的，所以不能靠省略头提升权限。

    越权/伪造不 403 而是降级成 held：宁可收紧也不打死正常调用；真要拒单，后面的
    风控前置会给出带 `code` 的明确理由（`risk.held_*`）。

    时段与额度不在这里判——那是用例层的事（`trading.application.session_window` +
    `orders.place_order`），保证 MCP/REST 两条入口同一套规则。
    """
    session_id = request.headers.get(SESSION_HEADER, "").strip()
    if not session_id:
        return (AccessLevel.FULL if identity.is_owner else AccessLevel.HELD), ""
    access = await access_of_session(session_id, agent_id=identity.agent.id)
    if access is None:
        return (AccessLevel.FULL if identity.is_owner else AccessLevel.HELD), session_id
    return access, session_id


class ProtectActionBody(BaseModel):
    """保护单触发后的动作（§5.5）。"""

    type: str = Field(..., description="far_limit / opposite_best / own_best / limit")
    price: Decimal | None = Field(
        None,
        description="type=limit 时的限价（0.01 的整数倍，0.01–1000000）",
    )
    buffer_bps: Decimal | None = Field(
        None, description="opposite_best 的让价（基点，0–10000）"
    )


class ProtectBody(BaseModel):
    """买入时绑定服务端止损/止盈（OCO，执行链 S1）。"""

    stop_loss_price: Decimal | None = Field(
        None, description="止损价（低于当前价；0.01 的整数倍，0.01–1000000）"
    )
    take_profit_price: Decimal | None = Field(
        None, description="止盈价（高于当前价；0.01 的整数倍，0.01–1000000）"
    )
    stop_loss_pct: Decimal | None = Field(None, description="止损回撤百分比，如 -5")
    take_profit_pct: Decimal | None = Field(None, description="止盈百分比，如 10")
    qty: int | None = Field(None, description="保护数量，默认=本单数量且不得超过")
    stop_action: ProtectActionBody | None = Field(None, description="止损动作，默认 far_limit")
    take_action: ProtectActionBody | None = Field(None, description="止盈动作，默认 opposite_best")


class PlaceOrderBody(BaseModel):
    code: str = Field(..., description="6 位证券代码")
    side: str = Field(..., description="buy / sell")
    price: Decimal = Field(..., gt=0, description="限价（拦截线）")
    qty: int = Field(..., gt=0, description="申报数量（股）")
    reason: str = Field("", max_length=500, description="下单理由（审计用）")
    idempotency_key: str | None = Field(None, max_length=80)
    account_id: UUID | None = Field(
        None,
        description="绑定的账户 id（多账户必须显式；不传只在有个人默认账户时兜底到它，"
        "比赛账户永远不会被自动兜底）",
    )
    protect: ProtectBody | None = Field(
        None, description="买入后服务端原生止损/止盈（OCO）；卖单不可绑定"
    )
    trial_budget_id: int | None = Field(
        None,
        ge=1,
        description="策略试验预算 id（item 635）：仅挂用已有预算的额外约束，不替代任何风控",
    )
    playbook_key: str | None = Field(
        None, max_length=64, min_length=1, description="打法归属 key（试验预算/评价口径）"
    )
    playbook_version: int | None = Field(
        None, ge=1, description="打法版本（试验预算/评价口径）"
    )

    @field_validator("idempotency_key", mode="after")
    @classmethod
    def _blank_idempotency_key_is_absent(cls, value: str | None) -> str | None:
        """空白串归一为 `None`（P2-3）：`""` 不是幂等键。

        空串落库会占住全局唯一索引 `uq_oms_order_idempotency_key`，之后任何账户
        再传 `""` 都撞唯一约束。`max_length=80` 仍是字段约束（超长 422），strip 只
        去掉首尾空白，非空键保持 strip 后取值。
        """
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class CancelOrderBody(BaseModel):
    reason: str = Field("", max_length=200)
    account_id: UUID | None = Field(
        None, description="账户 id（多账户时显式指定；不传走个人默认账户）"
    )


@router.get("/portfolio/account")
async def get_account(
    request: Request,
    identity: AgentIdentityDep,
    account_id: Annotated[UUID | None, Query(description="指定账户；不传走个人默认账户（比赛账户必须显式传）")] = None,
    scope: ScopeParam = "self",
):
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await portfolio_uc.get_account(
            repo,
            container.market,
            container.settings,
            principal_id=identity.principal.id,
            agent_id=identity.agent.id,
            account_id=account_id,
            scope=scope,
            owner_user_id=identity.agent.owner_user_id,
            tool="account_query",
        )
    return api_ok(result.to_dict())


@router.get("/portfolio/accounts")
async def list_accounts(
    request: Request,
    identity: AgentIdentityDep,
    scope: ScopeParam = "self",
):
    """该 agent 全部未撤销绑定的账户（多账户维度，item 159）。

    只列自己绑过的：别人的账户**压根不出现**（不是 403）。`source` 区分
    personal / contest，`is_default` 标出「不传 `account_id` 时命中的户」。
    `scope=owner` 时列出同一个 owner 名下所有 agent 的账户（只读，S6）。
    """
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await portfolio_uc.list_accounts(
            repo,
            container.market,
            container.settings,
            principal_id=identity.principal.id,
            agent_id=identity.agent.id,
            scope=scope,
            owner_user_id=identity.agent.owner_user_id,
            tool="account_query",
        )
    return api_ok(result.to_dict())


@router.get("/portfolio/position")
async def list_positions(
    request: Request,
    identity: AgentIdentityDep,
    account_id: Annotated[UUID | None, Query(description="指定账户；不传走个人默认账户（比赛账户必须显式传）")] = None,
    scope: ScopeParam = "self",
):
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await portfolio_uc.list_positions(
            repo,
            container.market,
            container.settings,
            principal_id=identity.principal.id,
            agent_id=identity.agent.id,
            account_id=account_id,
            scope=scope,
            owner_user_id=identity.agent.owner_user_id,
            tool="position_query",
        )
    return api_ok(_as_items(result))


@router.get("/portfolio/order")
async def list_orders(
    request: Request,
    identity: AgentIdentityDep,
    status: Annotated[
        list[str] | None, Query(description="submitted/partial/filled/cancelled/expired")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    account_id: Annotated[UUID | None, Query(description="指定账户；不传走个人默认账户（比赛账户必须显式传）")] = None,
    scope: ScopeParam = "self",
):
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await portfolio_uc.list_orders(
            repo,
            container.settings,
            statuses=status,
            limit=limit,
            principal_id=identity.principal.id,
            agent_id=identity.agent.id,
            account_id=account_id,
            scope=scope,
            owner_user_id=identity.agent.owner_user_id,
            tool="order_query",
        )
    return api_ok(_as_items(result))


@router.get("/portfolio/trade")
async def list_trades(
    request: Request,
    identity: AgentIdentityDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    account_id: Annotated[UUID | None, Query(description="指定账户；不传走个人默认账户（比赛账户必须显式传）")] = None,
    scope: ScopeParam = "self",
):
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await portfolio_uc.list_trades(
            repo,
            container.settings,
            limit=limit,
            principal_id=identity.principal.id,
            agent_id=identity.agent.id,
            account_id=account_id,
            scope=scope,
            owner_user_id=identity.agent.owner_user_id,
            tool="ledger_get",
        )
    return api_ok(_as_items(result))


@router.get("/portfolio/ledger")
async def list_ledger(
    request: Request,
    identity: AgentIdentityDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    account_id: Annotated[UUID | None, Query(description="指定账户；不传走个人默认账户（比赛账户必须显式传）")] = None,
    scope: ScopeParam = "self",
):
    container = _container(request)
    async with container.repo_scope() as repo:
        account = await order_uc.resolve_read_account(
            repo,
            container.settings,
            identity.principal.id,
            agent_id=identity.agent.id,
            account_id=account_id,
            scope=scope,
            owner_user_id=identity.agent.owner_user_id,
            tool="ledger_get",
        )
        entries = await repo.list_ledger(account.id, limit=limit)
    return api_ok({"entries": [e.to_payload() for e in entries], "account_id": account.id})


class ReplaceOrderBody(BaseModel):
    """改单（执行链 S3 §7.1）：原子撤旧 + 建新，side/code/account 不可变。"""

    price: Decimal = Field(..., gt=0, description="新限价（拦截线）")
    qty: int = Field(..., gt=0, description="新申报数量（股），不得低于已成交数量")
    reason: str = Field("", max_length=200, description="改单理由（审计用，≤200 字）")
    account_id: UUID | None = Field(
        None, description="账户 id（多账户时显式指定；不传走个人默认账户）"
    )


class CancelAllBody(BaseModel):
    """批量撤单（执行链 S3 §7.2）：按账户/代码/方向撤在途委托。"""

    code: str | None = Field(None, description="只撤该 6 位代码的委托")
    side: str | None = Field(None, description="只撤该方向：buy / sell")
    include_triggers: bool = Field(
        False, description="同时撤销服务端保护单（OCO 整组）；默认 false 不动保护"
    )
    account_id: UUID | None = Field(
        None, description="账户 id（多账户时显式指定；不传走个人默认账户）"
    )
    cursor: str | None = Field(
        None, description="上一批返回的 next_cursor；用于继续撤下一批"
    )


# 静态路径 /order/cancel-all 必须在动态路径 /order/{order_id} 之前注册。
@router.post("/order/cancel-all")
async def cancel_all_orders(
    request: Request,
    identity: AgentIdentityDep,
    body: CancelAllBody | None = None,
):
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await order_uc.cancel_orders(
            repo,
            container.settings,
            principal_id=identity.principal.id,
            agent_id=identity.agent.id,
            account_id=(body.account_id if body else None),
            code=(body.code if body else None),
            side=(body.side if body else None),
            include_triggers=(body.include_triggers if body else False),
            cursor=(body.cursor if body else None),
        )
    return api_ok(result.to_dict())


@router.put("/order/{order_id}")
async def replace_order(
    request: Request,
    order_id: int,
    body: ReplaceOrderBody,
    identity: AgentIdentityDep,
):
    access, session_id = await _session_access(request, identity)
    container = _container(request)
    cmd = order_uc.ReplaceOrderCommand(
        order_id=order_id,
        price=body.price,
        qty=body.qty,
        reason=body.reason,
        account_id=body.account_id,
        session_access=access.value,
        session_id=session_id or None,
    )
    async with container.repo_scope() as repo:
        result = await order_uc.replace_order(
            repo,
            container.market,
            container.settings,
            cmd,
            principal_id=identity.principal.id,
            agent_id=identity.agent.id,
            limit_up_history=container.limit_up_history,
            scene_memory=container.scene_memory,
            trial_guard=getattr(repo, "trial_guard", None),
            strategy_guard=getattr(repo, "strategy_guard", None),
        )
    return api_ok(result.to_dict())


@router.get("/order/{order_id}")
async def get_order(
    request: Request,
    order_id: int,
    identity: AgentIdentityDep,
    account_id: Annotated[UUID | None, Query(description="指定账户；不传走默认户")] = None,
    scope: ScopeParam = "self",
):
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await portfolio_uc.get_order(
            repo,
            container.settings,
            order_id,
            principal_id=identity.principal.id,
            agent_id=identity.agent.id,
            account_id=account_id,
            scope=scope,
            owner_user_id=identity.agent.owner_user_id,
            tool="order_query",
        )
    return api_ok(_as_items(result))


@router.post("/order")
async def place_order(request: Request, body: PlaceOrderBody, identity: AgentIdentityDep):
    access, session_id = await _session_access(request, identity)
    container = _container(request)
    if not (body.idempotency_key or "").strip() and await batch_order_key_required(session_id, identity.agent.id):
        raise InvalidArgument("批次下单须提供稳定的 idempotency_key，重试沿用同一个键")
    cmd = order_uc.PlaceOrderCommand(
        code=body.code,
        side=body.side,
        price=body.price,
        qty=body.qty,
        reason=body.reason,
        idempotency_key=body.idempotency_key,
        agent_id=identity.agent.id,
        account_id=body.account_id,
        session_access=access.value,
        session_id=session_id or None,
        protect=(
            body.protect.model_dump(exclude_none=True) if body.protect is not None else None
        ),
        trial_budget_id=body.trial_budget_id,
        playbook_key=body.playbook_key,
        playbook_version=body.playbook_version,
    )
    async with container.repo_scope() as repo:
        result = await order_uc.place_order(
            repo,
            container.market,
            container.settings,
            cmd,
            principal_id=identity.principal.id,
            protection_health=container.trigger_engine.health,
            limit_up_history=container.limit_up_history,
            scene_memory=container.scene_memory,
            trial_guard=getattr(repo, "trial_guard", None),
            strategy_guard=getattr(repo, "strategy_guard", None),
        )
    return api_ok(result.to_dict())


@router.post("/order/{order_id}/cancel")
async def cancel_order(
    request: Request,
    order_id: int,
    identity: AgentIdentityDep,
    body: CancelOrderBody | None = None,
):
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await order_uc.cancel_order(
            repo,
            container.settings,
            order_id,
            reason=(body.reason if body else ""),
            principal_id=identity.principal.id,
            agent_id=identity.agent.id,
            account_id=(body.account_id if body else None),
        )
    return api_ok(result.to_dict())


@router.get("/portfolio/trigger")
async def list_triggers(
    request: Request,
    identity: AgentIdentityDep,
    status: Annotated[
        list[str] | None,
        Query(description="pending_fill/armed/paused/firing/child_live/filled/cancelled/expired/rejected"),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    account_id: Annotated[UUID | None, Query(description="指定账户；不传走个人默认账户（比赛账户必须显式传）")] = None,
):
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await portfolio_uc.list_triggers(
            repo,
            container.settings,
            statuses=status,
            limit=limit,
            principal_id=identity.principal.id,
            agent_id=identity.agent.id,
            account_id=account_id,
        )
    return api_ok(_as_items(result))


@router.get("/trigger/{trigger_id}")
async def get_trigger(
    request: Request,
    trigger_id: int,
    identity: AgentIdentityDep,
    account_id: Annotated[UUID | None, Query(description="指定账户；不传走个人默认户")] = None,
):
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await portfolio_uc.get_trigger(
            repo,
            container.settings,
            trigger_id,
            principal_id=identity.principal.id,
            agent_id=identity.agent.id,
            account_id=account_id,
        )
    return api_ok(_as_items(result))


class CancelTriggerBody(BaseModel):
    oco: bool = Field(True, description="OCO 组默认整组撤；false 只撤该腿")
    reason: str = Field("", max_length=200)
    account_id: UUID | None = Field(None, description="账户 id（多账户时显式指定）")


@router.post("/trigger/{trigger_id}/cancel")
async def cancel_trigger(
    request: Request,
    trigger_id: int,
    identity: AgentIdentityDep,
    body: CancelTriggerBody | None = None,
):
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await order_uc.cancel_trigger(
            repo,
            container.settings,
            trigger_id,
            oco=(body.oco if body else True),
            reason=(body.reason if body else ""),
            principal_id=identity.principal.id,
            agent_id=identity.agent.id,
            account_id=(body.account_id if body else None),
        )
    return api_ok(result.to_dict())


@router.post("/trading/roll-t1")
async def trigger_roll_t1(request: Request, _actor: OwnerOrServiceDep):
    """手动补跑 T+1 解锁（运维/演示用；幂等，已跑过返回空）。运维通道（owner / service）。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        results = await roll_t1(
            repo,
            calendar=container.matcher._calendar,
            force_session=container.settings.matcher_force_session,
        )
    return api_ok({"results": results})


# ---------------------------------------------------------------- 熔断（事故态）


class ClearBreakerBody(BaseModel):
    note: str = Field(default="", max_length=200)


class KillSwitchBody(BaseModel):
    enabled: bool
    reason: str = Field(default="", max_length=200)


@router.get("/risk/kill-switch")
async def get_kill_switch(request: Request, identity: AgentIdentityDep):
    """全局紧急停止当前状态（只读，agent 工具 / 前端横幅用；需 agent 身份）。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        switch = await kill_switch_uc.read_switch(repo)
    return api_ok(switch.to_payload())


@router.get("/risk/protection")
async def get_protection_health(request: Request, identity: AgentIdentityDep):
    """触发引擎健康（§5.12 风险第 1 行；需 agent 身份）。

    `stale=true` 表示引擎连续 >2 个撮合周期没成功跑完，armed 保护不再可信：
    平台会拒「带 protect 的新 BUY」（`risk.protection_unavailable`），平仓不受限。
    """
    container = _container(request)
    return api_ok(container.trigger_engine.health())


@router.post("/risk/kill-switch")
async def set_kill_switch(request: Request, body: KillSwitchBody, actor: OwnerDep):
    """置位 / 解除全局紧急停止（owner 通道，二次动作靠前端确认；落审计 + 投 P0 事件）。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        switch, changed = await kill_switch_uc.set_switch(
            repo, enabled=body.enabled, by=actor, reason=body.reason
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="owner",
                actor_id=actor,
                action="system.kill_switch",
                subject_type="system",
                subject_id="kill_switch",
                result="success",
                detail={"enabled": switch.enabled, "reason": switch.reason},
            ),
        )
        await repo.commit()
    return api_ok({**switch.to_payload(), "changed": changed})


@router.get("/risk/breakers")
async def list_breakers(
    request: Request,
    identity: AgentIdentityDep,
    status: Annotated[str | None, Query(description="active / cleared / all")] = "active",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    scope: ScopeParam = "self",
):
    """熔断列表（前端/运维看「今天谁被冻了」）。

    `scope=owner` 时列出同一个 owner 名下所有 agent 的熔断（只读快照，S6），
    并对读到的他人熔断落 `account.cross_agent_read` 审计。
    """
    container = _container(request)
    wanted = None if status == "all" else BreakerStatus(status or "active")
    async with container.repo_scope() as repo:
        account_ids: set[UUID] | None = None
        own_account_ids: set[UUID] = set()
        if scope == "owner" and identity.agent.owner_user_id is not None:
            bindings = await repo.list_bindings_by_owner(identity.agent.owner_user_id)
            account_ids = {b.account_id for b in bindings}
            own_account_ids = {b.account_id for b in bindings if b.agent_id == identity.agent.id}
        rows = await repo.list_breakers(status=wanted, limit=limit, account_ids=account_ids)
        if account_ids is not None:
            for row in rows:
                if (
                    row.account_id in account_ids
                    and row.account_id not in own_account_ids
                    and row.agent_id is not None
                ):
                    await order_uc.audit_cross_agent_read(
                        repo,
                        reader_agent_id=identity.agent.id,
                        target_agent_id=row.agent_id,
                        account_id=row.account_id,
                        tool="risk_get",
                    )
    return api_ok({"items": [row.to_payload() for row in rows], "count": len(rows)})


@router.post("/risk/breakers/{breaker_id}/clear")
async def clear_breaker(
    request: Request, breaker_id: int, body: ClearBreakerBody, actor: OwnerDep
):
    """人工解除熔断（`docs/risk-control.md` §五：事故态必需人工签字）。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        breaker = await breaker_uc.clear_breaker(
            repo, breaker_id, by=actor, note=body.note
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="owner",
                actor_id=actor,
                action="risk.breaker.clear",
                subject_type="breaker",
                subject_id=str(breaker_id),
                result="success",
                detail={"account_id": breaker.account_id, "note": body.note},
            ),
        )
        await repo.commit()
    return api_ok(breaker.to_payload())
