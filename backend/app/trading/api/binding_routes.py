"""用户通道的账户与绑定管理：agent 与股票账户**分开管理**。

口径（用户 2026-11-21 定，替代 2026-11-20 的共账户版本）：
1. agent 与账户各自独立管理：agent 可绑 0..n 个账户，**一个账户最多绑 1 个 agent**，也可不绑；
2. 账户所有权 = `capital_account.principal_id` 属于当前用户或其名下 agent；
3. 有交易记录的账户只能归档、不能删除（`DeleteAccount` 会数记录后拒删）；
   本人自助归档/删除见 `POST /my/accounts/{id}/archive`、`DELETE /my/accounts/{id}`，
   前置闸门在 `ArchivePersonalAccount` / `DeletePersonalAccount`；
4. 归档账户退出下单解析（`orders.resolve_account` 只看未归档）与汇总，历史全保留。
"""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.identity.api.deps import AgentIdentityDep, UserDep
from app.identity.application.users import ListMyAgents
from app.identity.domain.models import Agent
from app.identity.infrastructure.role_catalog import SqlRoleCatalog
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import now_cn, trade_date_of
from app.trading.application import breaker as breaker_uc
from app.trading.application.binding import (
    ArchivePersonalAccount,
    BindAccount,
    BindAccountPlaybook,
    DeletePersonalAccount,
    ListAgentAccounts,
    SetDefaultAccount,
    UnbindAccount,
)
from app.trading.application.contest_gate import contest_binding_lock
from app.trading.application.portfolio import _quote_map, effective_playbook_fields
from app.trading.domain.account_rules import MANDATE_FIELDS, update_account_rules

router = APIRouter(
    prefix="/api/v1", tags=["trading"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

_CENT = Decimal("0.01")


async def role_template_of(session, role_name: str | None) -> dict[str, object] | None:
    """取角色模板作为建户规则的兜底来源（item 275 S3）；未指定角色返回 None。

    角色不存在直接 404，不静默落默认——否则用户以为自己选的角色生效了。
    """
    if not role_name:
        return None
    catalog = SqlRoleCatalog(session)
    profile = await catalog.role_profile(role_name)
    if profile is None:
        raise NotFound(f"角色模板 {role_name} 不存在", code="account.bad_role")
    template: dict[str, object] = dict(profile)
    mandate = await catalog.role_mandate(role_name)
    if mandate:
        template["mandate"] = mandate
    return template


class CreateAccountBody(BaseModel):
    name: str = Field("", max_length=32, description="账户显示名，留空自动取「账户 #id」")
    initial_capital: float = Field(1_000_000.0, gt=0, le=1_000_000_000)


class RenameAccountBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=32)


class MyAccountRulesBody(BaseModel):
    """用户自有股票账户的执行边界；mandate 是硬风控，打法列表是允许使用的白名单。"""

    model_config = ConfigDict(extra="forbid")

    max_position_pct: Decimal | None = Field(None, gt=0, le=1)
    max_gross_pct: Decimal | None = Field(None, gt=0, le=1)
    max_daily_loss_pct: Decimal | None = Field(None, gt=0, le=1)
    max_trades_per_day: int | None = Field(None, ge=0, le=1000)
    allowed_boards: list[str] | None = None
    allowed_playbooks: list[str] | None = None


class MyBreakerClearBody(BaseModel):
    """用户自助解除日亏损熔断。`note` 写进审计与熔断备注（可空）。"""

    model_config = ConfigDict(extra="forbid")

    note: str = Field("", max_length=200, description="解除原因，留空也行")


class BindBody(BaseModel):
    account_id: UUID = Field(...)
    is_default: bool = False


def _container(request: Request):
    return request.app.state.trading


async def _own_agents(session, user, *, include_deleted: bool = False) -> list[Agent]:
    return await ListMyAgents(SqlIdentityRepository(session)).execute(
        user.user.id, include_deleted=include_deleted
    )


async def _my_principals(session, user, *, include_deleted: bool = True) -> set[UUID]:
    """「我的账户」覆盖的 principal：用户本人 + 名下每个 agent 各自的 principal。

    账户归属跟着 principal 走，不跟着 agent 的生命周期走：删除 agent 只停它的交易
    能力，现金账户（含比赛奖金账户）仍在用户名下。所以这里默认把软删 agent 的
    principal 也算进来——`/my/accounts` 与详情必须仍能看到、能操作这笔钱。
    需要「当前可操作 agent」的调用方（account 绑定写入口）单独传 `False`。
    """
    principals = {user.principal_id}
    for agent in await _own_agents(session, user, include_deleted=include_deleted):
        principals.add(agent.principal_id)
    return principals


async def _owned_agent(
    session, user, agent_id: UUID, *, include_deleted: bool = True
) -> Agent:
    for agent in await _own_agents(session, user, include_deleted=include_deleted):
        if agent.id == agent_id:
            return agent
    raise NotFound("agent 不存在", code="agent.not_owned")


async def _owned_account(repo, session, user, account_id: UUID, *, for_update: bool = False):
    # `for_update` 的调用方都是「先读后改」的写路径（规则更新）：必须锁内列读。
    # `get_account(for_update=True)` 只加锁不刷新，命中身份映射时仍是旧快照
    # （roadmap #20③），随后 `save_account` 会把并发入金/结算写回旧值。
    if for_update:
        account = await repo.get_account_for_update(account_id)
    else:
        account = await repo.get_account(account_id)
    if account is None or account.principal_id not in await _my_principals(session, user):
        # 与「不存在」同码：不暴露别人账户是否存在
        raise NotFound("账户不存在", code="account.not_found")
    return account


async def _active_daily_loss_breaker(repo, account) -> dict[str, object] | None:
    """该账户当日生效中的日亏损熔断（账户级，跨日/已解除返回 None）。

    `get_breaker` 只按 kind 取当天那行；`is_active` 再挡掉已解除的。归档账户也照常
    返回——owner 需要在归档账户里看见并解除误触发的熔断。
    """
    if account.id is None:
        return None
    today = trade_date_of(now_cn())
    breaker = await repo.get_breaker(account.id, today)
    if breaker is None or not breaker.is_active(today):
        return None
    return breaker.to_payload()


def _account_payload(
    account,
    *,
    bound_agent_ids: list[UUID] | None = None,
    market_value: Decimal | None = None,
    contest_lock: dict[str, object] | None = None,
    breaker: dict[str, object] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "account_id": account.id,
        "name": account.name,
        "principal_id": account.principal_id,
        "source": account.source,
        # item 378：控制台要区分「比赛专用账户」并禁用解绑，判据给全，别让前端自己拼
        "contest_id": account.contest_id,
        "is_contest": account.is_contest,
        "currency": account.currency,
        "initial_capital": float(account.initial_capital),
        "cash": float(account.cash),
        "available_cash": float(account.available_cash),
        "archived_at": account.archived_at,
        "archived": account.archived,
        # item 385：熔断按账户展示（null = 当日无生效熔断），前端横幅直接用这个字段，
        # 不要再去 `/risk/breakers` 全量列表里按 agent 猜。
        "breaker": breaker,
        # 账户主打法 id（NULL = 跟随 agent 主打法）；生效 key/来源由
        # `effective_playbook_fields` 统一解析（/my/accounts、account_query、绑定入口共用）
        "playbook_id": account.playbook_id,
        "rules": account.rules.to_payload(),
    }
    payload.update(contest_lock or {})
    if bound_agent_ids is not None:
        payload["bound_agent_ids"] = bound_agent_ids
        # 「一账户一 agent」后这是 0 或 1 个，前端按单值用更方便
        payload["bound_agent_id"] = bound_agent_ids[0] if bound_agent_ids else None
    if market_value is not None:
        equity = (account.cash + market_value).quantize(_CENT)
        payload["market_value"] = float(market_value)
        payload["equity"] = float(equity)
        payload["total_pnl"] = float((equity - account.initial_capital).quantize(_CENT))
        payload["today_pnl"] = (
            float((equity - account.day_start_equity).quantize(_CENT))
            if account.day_start_equity is not None else None
        )
    return payload


async def _contest_lock_fields(repo, account) -> dict[str, object] | None:
    """比赛账户的锁定投影（`contest`/`contest_phase`/`binding_locked`/理由）。

    非比赛账户返回 `None`——`_account_payload` 里已有 `contest_id` / `is_contest`，
    个人账户不需要多这几个字段。
    """
    if not account.is_contest or account.contest_id is None:
        return None
    gate = await repo.contest_trade_gate(account.contest_id)
    return contest_binding_lock(
        gate,
        today=trade_date_of(now_cn()),
        contest_id=account.contest_id,
    )


# --------------------------------------------------------------------- 汇总


@router.get("/my/overview")
async def my_overview(user: UserDep, request: Request):
    """「我的」页顶部汇总：agent 数、账户数、总权益与收益。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        agents = await _own_agents(repo.session, user)
        # 账户聚合要带上软删 agent 的 principal（钱不会随 agent 删除消失）；
        # agent 计数仍只算活 agent，避免「已删除」出现在汇总里。
        principals = await _my_principals(repo.session, user)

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
        bound_agent_ids: set[UUID] = set()
        unbound = 0
        for account in active:
            cash += account.cash
            initial += account.initial_capital
            for position in holdings.get(account.id, []):
                quote = quotes.get(position.code)
                price = quote.price if quote is not None else position.last_price
                market_value += (position.qty_total * price).quantize(_CENT)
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
        valuations = []
        for principal_id in sorted(principals):
            for account in await repo.list_accounts_by_principal(
                principal_id, include_archived=include_archived
            ):
                bindings = await repo.list_bindings_by_account(account.id)
                fields = await effective_playbook_fields(
                    repo,
                    account,
                    agent_id=bindings[0].agent_id if bindings else None,
                )
                items.append(
                    {
                        **_account_payload(
                            account,
                            bound_agent_ids=[b.agent_id for b in bindings],
                            contest_lock=await _contest_lock_fields(repo, account),
                            breaker=await _active_daily_loss_breaker(repo, account),
                        ),
                        **fields,
                    }
                )
                positions = await repo.list_positions(account.id)
                valuations.append((account, positions, items[-1]))
        quotes, _ = await _quote_map(
            container.market, sorted({p.code for _, positions, _ in valuations for p in positions})
        )
        for account, positions, payload in valuations:
            market_value = sum(
                (p.qty_total * (quotes[p.code].price if p.code in quotes else p.last_price)
                 for p in positions), Decimal(0)
            ).quantize(_CENT)
            values = _account_payload(account, market_value=market_value)
            for key in ("market_value", "equity", "total_pnl", "today_pnl"):
                payload[key] = values[key]
            payload["position_count"] = len(positions)
    # 在用账户排前面，归档的沉底
    items.sort(key=lambda item: (bool(item["archived"]), item["account_id"]))
    return api_ok({"items": items, "count": len(items)})


@router.get("/my/accounts/{account_id}")
async def my_account_detail(user: UserDep, request: Request, account_id: UUID):
    """账户详情：资金 / 市值重估 + 业务记录计数（决定能否删除）。

    归属校验与列表同口径：别人的账户和「不存在」一律 404 `account.not_found`（防枚举）。
    已归档账户照常返回（详情页要显示「已归档」标记），不过滤 `archived`。
    市值口径照抄 `my_agent_accounts` / `/my/overview`：行情缺失时退回持仓快照价，
    并把 `{code}:quote.missing` 记进 gaps（缺数据写 gap，不当 0 放行）。
    """
    container = _container(request)
    async with container.repo_scope() as repo:
        account = await _owned_account(repo, repo.session, user, account_id)
        positions = await repo.list_positions(account.id)
        quotes, missing = await _quote_map(
            container.market, sorted({p.code for p in positions})
        )
        market_value = Decimal("0.00")
        for position in positions:
            quote = quotes.get(position.code)
            price = quote.price if quote is not None else position.last_price
            market_value += (position.qty_total * price).quantize(_CENT)
        bindings = await repo.list_bindings_by_account(account.id)
        playbook = await effective_playbook_fields(
            repo, account, agent_id=bindings[0].agent_id if bindings else None
        )
        activity = await repo.count_account_activity(account.id)
        contest_lock = await _contest_lock_fields(repo, account)
        breaker = await _active_daily_loss_breaker(repo, account)
    return api_ok(
        {
            **_account_payload(
                account,
                bound_agent_ids=[b.agent_id for b in bindings],
                market_value=market_value,
                contest_lock=contest_lock,
                breaker=breaker,
            ),
            **playbook,
            "activity": activity,
            "position_count": len(positions),
            "gaps": [f"{code}:quote.missing" for code in missing],
        }
    )


@router.post("/my/accounts/{account_id}/breaker/clear")
async def clear_my_account_breaker(
    user: UserDep,
    request: Request,
    account_id: UUID,
    body: MyBreakerClearBody | None = None,
):
    """用户自助解除**自己账户**当日的日亏损熔断（item 385）。

    口径：
    - 只认账户：不传 breaker_id，按 `(account_id, today, daily_loss)` 找，天然不会
      越权到别人的账户（归属校验同 `/my/accounts`，他人账户一律 404 `account.not_found`）；
    - 只解熔断闸门：当日亏损 mandate 仍独立判定，权益仍在阈值下方时开新仓还会被
      `risk.mandate.daily_loss` 拒——「解除即恢复」只在权益回到线上之后成立；
    - 留痕：审计 `risk.breaker.clear`（与 owner/admin 同一 action），`cleared_by=user:<name>`，
      `cleared_at` 由 repo 写，不删行；重复调用返回 409 `risk.breaker.not_active`。
    """
    container = _container(request)
    async with container.repo_scope() as repo:
        account = await _owned_account(repo, repo.session, user, account_id)
        today = trade_date_of(now_cn())
        breaker = await repo.get_breaker(account.id, today)
        if breaker is None or not breaker.is_active(today):
            raise Conflict("该账户当日没有生效中的日亏损熔断", code="risk.breaker.not_active")
        cleared = await breaker_uc.clear_breaker(
            repo, breaker.id or 0, by=f"user:{user.username}", note=body.note if body else ""
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(user.user.id),
                action="risk.breaker.clear",
                subject_type="breaker",
                subject_id=str(breaker.id),
                result="success",
                detail={
                    "account_id": breaker.account_id,
                    "kind": str(breaker.kind),
                    "via": "my_accounts",
                    "note": body.note if body else "",
                    "loss_pct": str(breaker.loss_pct),
                    "limit_pct": str(breaker.limit_pct),
                },
            ),
        )
        await repo.commit()
    return api_ok(
        {
            **cleared.to_payload(),
            "account_id": account.id,
            "account_name": account.name,
            "gate_open": True,
        }
    )


@router.patch("/my/accounts/{account_id}/rules")
async def update_my_account_rules(
    user: UserDep, request: Request, account_id: UUID, body: MyAccountRulesBody
):
    """更新用户自有账户的实际交易约束（下单立即读取此账户 rules）。"""
    if not body.model_dump(exclude_none=True):
        raise InvalidArgument("没有要更新的账户规则", code="account.no_rules_change")
    container = _container(request)
    async with container.repo_scope() as repo:
        account = await _owned_account(repo, repo.session, user, account_id, for_update=True)
        if account.archived:
            raise InvalidArgument("已归档账户不可修改交易规则", code="account.archived")
        if account.source == "contest" or account.contest_id is not None:
            raise InvalidArgument("比赛账户的交易规则由赛制指定", code="account.contest_rules")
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
        )
        if account.rules.mandate.max_position_pct > account.rules.mandate.max_gross_pct:
            raise InvalidArgument("单票上限不能高于总仓上限", code="account.bad_mandate")
        await repo.save_account(account)
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(user.user.id),
                action="account.rules.update",
                subject_type="account",
                subject_id=str(account_id),
                result="success",
                detail={"before": before, "after": account.rules.to_payload()},
            ),
        )
        await repo.commit()
        bindings = await repo.list_bindings_by_account(account_id)
    return api_ok(_account_payload(account, bound_agent_ids=[b.agent_id for b in bindings]))


@router.post("/my/accounts/{account_id}/archive")
async def archive_my_account(user: UserDep, request: Request, account_id: UUID):
    """归档自己的股票账户：可用现金全额退回本金池、解绑 agent、退出下单解析。

    比赛账户与「有持仓 / 在途委托」的账户直接 409（见 `ArchivePersonalAccount`）。
    `capital_returned` 是本次退回本金池的金额，重复归档为 0。
    """
    container = _container(request)
    async with container.repo_scope() as repo:
        await _owned_account(repo, repo.session, user, account_id)
        outcome = await ArchivePersonalAccount(repo).execute(account_id=account_id)
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(user.user.id),
                action="account.archive",
                subject_type="account",
                subject_id=str(account_id),
                result="success",
                detail={"capital_returned": str(outcome.refunded)},
            ),
        )
        await repo.commit()
    return api_ok(
        {
            **_account_payload(outcome.account, bound_agent_ids=[]),
            "capital_returned": str(outcome.refunded),
        }
    )


@router.delete("/my/accounts/{account_id}")
async def delete_my_account(user: UserDep, request: Request, account_id: UUID):
    """删除自己的空账户：只允许「已归档 + 无流水 + 无持仓」的账户。

    有交易/资金流水的账户删掉就丢了审计与对账依据，一律 409 提示改用归档。
    """
    container = _container(request)
    async with container.repo_scope() as repo:
        await _owned_account(repo, repo.session, user, account_id)
        counts = await DeletePersonalAccount(repo).execute(account_id=account_id)
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(user.user.id),
                action="account.delete",
                subject_type="account",
                subject_id=str(account_id),
                result="success",
                detail=counts,
            ),
        )
        await repo.commit()
    return api_ok({"account_id": str(account_id), "deleted": True})


class AccountPlaybookBody(BaseModel):
    """账户主打法入参：`playbook_id` 与 `clear` 二选一。"""

    model_config = ConfigDict(extra="forbid")
    playbook_id: int | None = Field(None, ge=1, description="打法 id；与 clear 二选一")
    clear: bool = Field(False, description="清除账户主打法，回退 agent 主打法")


def _playbook_target(body: AccountPlaybookBody) -> int | None:
    if body.clear and body.playbook_id is not None:
        raise InvalidArgument(
            "playbook_id 与 clear 只能给一个", code="playbook.invalid"
        )
    if not body.clear and body.playbook_id is None:
        raise InvalidArgument(
            "playbook_id 与 clear 必须给一个", code="playbook.invalid"
        )
    return None if body.clear else body.playbook_id


@router.put("/my/accounts/{account_id}/playbook")
async def bind_my_account_playbook(
    user: UserDep, request: Request, account_id: UUID, body: AccountPlaybookBody
):
    """owner 给账户绑定/清除主打法。

    owner 不受绑定关系限制（可为未绑定 agent 的账户设置）；账号打法仍必须落在该账户
    自己的 `allowed_playbooks` 白名单内（空 = 不限），由领域校验兜底。
    """
    target = _playbook_target(body)
    container = _container(request)
    async with container.repo_scope() as repo:
        owned = await _owned_account(repo, repo.session, user, account_id)
        before = owned.playbook_id
        bindings = await repo.list_bindings_by_account(account_id)
        account = await BindAccountPlaybook(repo).execute(
            account_id=account_id, playbook_id=target
        )
        fields = await effective_playbook_fields(
            repo, account, agent_id=bindings[0].agent_id if bindings else None
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="owner",
                actor_id=str(user.user.id),
                action="account.playbook.bind",
                subject_type="account",
                subject_id=str(account_id),
                result="success",
                detail={"before": before, "after": account.playbook_id, **fields},
            ),
        )
        await repo.commit()
    return api_ok({**_account_payload(account), **fields, "changed": before != account.playbook_id})


@router.put("/agent/accounts/{account_id}/playbook")
async def bind_agent_account_playbook(
    identity: AgentIdentityDep,
    request: Request,
    account_id: UUID,
    body: AccountPlaybookBody,
):
    """agent 给自己的**已绑定账户**绑定/清除主打法（未绑定按 404，防枚举）。

    白名单收紧后的存量打法不自动清空：设置时校验，下单时再校验（`risk.mandate.playbook`）。
    """
    target = _playbook_target(body)
    container = _container(request)
    async with container.repo_scope() as repo:
        existing = await repo.get_account(account_id)
        before = existing.playbook_id if existing is not None else None
        account = await BindAccountPlaybook(repo).execute(
            account_id=account_id,
            playbook_id=target,
            agent_id=identity.agent.id,
        )
        fields = await effective_playbook_fields(
            repo, account, agent_id=identity.agent.id
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="account.playbook.bind",
                subject_type="account",
                subject_id=str(account_id),
                result="success",
                detail={"before": before, "after": account.playbook_id, **fields},
            ),
        )
        await repo.commit()
    return api_ok({**_account_payload(account), **fields, "changed": before != account.playbook_id})


# 账户的开通 / 改名 / 归档 / 删除统一在管理后台（`admin_account_routes.py`）。
# 用户侧只允许修改自己拥有账户的交易规则；资金与账户生命周期操作仍由后台管理。

# ----------------------------------------------------------- agent ↔ 账户绑定


@router.get("/my/agents/{agent_id}/accounts")
async def my_agent_accounts(user: UserDep, request: Request, agent_id: UUID):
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
        # 锁定信息在事务内取（repo_scope 出去之后没有可用的 repo）
        locks = {account.id: await _contest_lock_fields(repo, account) for _, account in pairs}
    items = []
    for binding, account in pairs:
        market_value = Decimal("0.00")
        for position in holdings.get(account.id, []):
            quote = quotes.get(position.code)
            price = quote.price if quote is not None else position.last_price
            market_value += (position.qty_total * price).quantize(_CENT)
        items.append(
            {
                **binding.to_payload(),
                **_account_payload(
                    account,
                    market_value=market_value,
                    contest_lock=locks.get(account.id),
                ),
            }
        )
    return api_ok({"items": items, "count": len(items)})


@router.post("/my/agents/{agent_id}/accounts")
async def bind_my_account(
    user: UserDep, request: Request, agent_id: UUID, body: BindBody
):
    container = _container(request)
    async with container.repo_scope() as repo:
        agent = await _owned_agent(repo.session, user, agent_id, include_deleted=False)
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
                actor_type="owner",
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
    return api_ok({**binding.to_payload(), "created": created})


@router.delete("/my/agents/{agent_id}/accounts/{account_id}")
async def unbind_my_account(
    user: UserDep, request: Request, agent_id: UUID, account_id: UUID
):
    container = _container(request)
    async with container.repo_scope() as repo:
        await _owned_agent(repo.session, user, agent_id, include_deleted=False)
        binding, promoted = await UnbindAccount(repo).execute(
            agent_id=agent_id, account_id=account_id
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="owner",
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
    user: UserDep, request: Request, agent_id: UUID, account_id: UUID
):
    container = _container(request)
    async with container.repo_scope() as repo:
        await _owned_agent(repo.session, user, agent_id, include_deleted=False)
        binding = await SetDefaultAccount(repo).execute(
            agent_id=agent_id, account_id=account_id
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="owner",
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
