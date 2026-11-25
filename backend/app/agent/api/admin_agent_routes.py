"""管理后台：Agent 管理（`docs/admin-console.md` §3.2）。

读侧：列表 + 详情（mandate / 唤醒策略 / 记忆 / 运行账 / 审计 / apikey）。
写侧：**绑定角色 + 打法**（`PATCH /agents/{id}`）、**暂停/恢复/停用**（`PATCH /agents/{id}/status`）、
**改 mandate**（`PATCH /agents/{id}/mandate`）、**吊销 apikey**（`POST /agents/{id}/apikeys/{key_id}/revoke`）。
apikey 只展示脱敏字段、不提供明文——库里存的是 sha256，明文只在签发时出现一次。

数据来源跨四个领域：agent 身份在 `identity`，账户与持仓在 `trading`，唤醒账在 `shared.events`，
记忆在 `agent`。后台是唯一的跨域只读组合点，所以聚合放在 api 层，不往领域里塞仓储方法；
写操作走 `agent.application.admin_binding` 的用例，存在性校验不进 api。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.agent.application.admin_agent_ops import (
    RevokeAgentApiKey,
    UpdateAgentMandate,
    UpdateAgentStatus,
)
from app.agent.application.admin_binding import KEEP, UpdateAgentBinding
from app.agent.infrastructure.admin_agent_repository import SqlAdminAgentRepository
from app.agent.infrastructure.admin_binding_repository import SqlAgentBindingRepository
from app.agent.infrastructure.models import AgendaItem, Desk, Note, Plan
from app.competition.infrastructure.models import Contest, ContestEntry
from app.core.config import settings
from app.identity.api.admin_deps import require_admin
from app.identity.application.presence import ONLINE_TTL_SECONDS, is_online
from app.identity.domain.admin import AdminPrincipal
from app.identity.domain.models import ApiKey, Mandate
from app.identity.infrastructure.models import Agent as AgentRow
from app.identity.infrastructure.models import AgentPlaybookLink as AgentPlaybookLinkRow
from app.identity.infrastructure.models import UserAccount as UserAccountRow
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.domain.budget import BudgetLimits, day_start
from app.shared.events.domain.usage import UsageSummary
from app.shared.events.infrastructure.models import Event, RunRecord, WakePolicy, WakeQueue
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.infra.models import AuditLog
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.pagination import attach_pagination, page_fact
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import now_utc, to_beijing_iso
from app.trading.infrastructure.models import (
    AgentAccountBinding,
    CapitalAccount,
    OmsPosition,
)

router = APIRouter(
    prefix="/api/v1/admin", tags=["admin-agent"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)
_AdminDep = Annotated[AdminPrincipal, Depends(require_admin("agent:agent:read"))]
_AdminWriteDep = Annotated[AdminPrincipal, Depends(require_admin("agent:agent:write"))]
_FreezeDep = Annotated[AdminPrincipal, Depends(require_admin("agent:agent:freeze"))]
_MandateDep = Annotated[AdminPrincipal, Depends(require_admin("risk:mandate:write"))]
_CredentialDep = Annotated[AdminPrincipal, Depends(require_admin("agent:credential:rotate"))]
_AuditDep = Annotated[AdminPrincipal, Depends(require_admin("audit:log:read"))]

# 没有 listener 心跳记录的旧 agent，继续用最近唤醒作为降级口径。
ONLINE_WINDOW = timedelta(minutes=2)
IDLE_WINDOW = timedelta(minutes=10)
PENDING_STATUSES = ("queued", "claimed", "running")
LIVE_CONTEST_STATUSES = ("applying", "running", "settling")
_CENT = Decimal("0.01")


def _money(value: Decimal) -> float:
    return float(Decimal(value).quantize(_CENT, rounding=ROUND_HALF_UP))


def _liveness(last_started: datetime | None, *, running: bool, now: datetime) -> str:
    if running:
        return "online"
    if last_started is None:
        return "offline"
    age = now - last_started
    if age <= ONLINE_WINDOW:
        return "online"
    if age <= IDLE_WINDOW:
        return "idle"
    return "offline"


def _agent_liveness(
    last_started: datetime | None,
    *,
    running: bool,
    listener_seen_at: datetime | None,
    has_listener_channel: bool,
    now: datetime,
) -> str:
    """优先按 listener 心跳判在线；只有没有心跳通道记录时才退回唤醒时间。"""
    if has_listener_channel:
        return (
            "online"
            if is_online(listener_seen_at, now=now, ttl_seconds=ONLINE_TTL_SECONDS)
            else "offline"
        )
    return _liveness(last_started, running=running, now=now)


def _iso(value: datetime | None) -> str | None:
    return to_beijing_iso(value) if value else None


async def _agent_core(session, agents: list[AgentRow]) -> dict[int, dict[str, Any]]:
    """一次批量取齐：归属人 / 最近唤醒 / 待处理唤醒 / 默认账户与权益 / 在赛比赛。

    返回 `{agent_id: 增量字段}`，调用方与基础字段合并。
    """
    ids = [a.id for a in agents]
    if not ids:
        return {}
    now = now_utc()
    core: dict[int, dict[str, Any]] = {i: {} for i in ids}

    owners = {
        user_id: username
        for user_id, username in (
            await session.execute(
                select(UserAccountRow.id, UserAccountRow.username).where(
                    UserAccountRow.id.in_([a.owner_user_id for a in agents if a.owner_user_id])
                )
            )
        ).all()
    }
    for agent in agents:
        core[agent.id]["owner_username"] = owners.get(agent.owner_user_id)

    # listener 心跳才代表执行端在线；最近唤醒只是旧 agent / 未安装 listener 时的降级信号。
    listener_channels = await SqlIdentityRepository(session).list_channels(ids, kind="listener")

    # 附加打法（item 122）：一次查完，避免逐 agent 查询
    additional: dict[int, list[int]] = {}
    for agent_id, playbook_id in (
        await session.execute(
            select(
                AgentPlaybookLinkRow.agent_id, AgentPlaybookLinkRow.playbook_id
            )
            .where(AgentPlaybookLinkRow.agent_id.in_(ids))
            .order_by(
                AgentPlaybookLinkRow.agent_id,
                AgentPlaybookLinkRow.created_at,
                AgentPlaybookLinkRow.playbook_id,
            )
        )
    ).all():
        additional.setdefault(agent_id, []).append(playbook_id)
    for agent in agents:
        core[agent.id]["additional_playbook_ids"] = additional.get(agent.id, [])

    last_runs = dict(
        (
            await session.execute(
                select(RunRecord.agent_id, func.max(RunRecord.started_at))
                .where(RunRecord.agent_id.in_(ids))
                .group_by(RunRecord.agent_id)
            )
        ).all()
    )
    running = {
        row[0]
        for row in (
            await session.execute(
                select(RunRecord.agent_id)
                .where(RunRecord.agent_id.in_(ids), RunRecord.state == "running")
                .distinct()
            )
        ).all()
    }
    pending = dict(
        (
            await session.execute(
                select(WakeQueue.agent_id, func.count())
                .where(WakeQueue.agent_id.in_(ids), WakeQueue.status.in_(PENDING_STATUSES))
                .group_by(WakeQueue.agent_id)
            )
        ).all()
    )
    dead = dict(
        (
            await session.execute(
                select(WakeQueue.agent_id, func.count())
                .where(WakeQueue.agent_id.in_(ids), WakeQueue.status == "dead")
                .group_by(WakeQueue.agent_id)
            )
        ).all()
    )

    # 绑定：一个 agent 可能绑多个账户，列表按「默认 > 最早绑定」取一个做门面
    bindings: dict[int, tuple[int, bool]] = {}
    for agent_id, account_id, is_default in (
        await session.execute(
            select(
                AgentAccountBinding.agent_id,
                AgentAccountBinding.account_id,
                AgentAccountBinding.is_default,
            )
            .where(
                AgentAccountBinding.agent_id.in_(ids),
                AgentAccountBinding.revoked_at.is_(None),
            )
            .order_by(AgentAccountBinding.is_default.desc(), AgentAccountBinding.id)
        )
    ).all():
        bindings.setdefault(agent_id, (account_id, is_default))

    accounts = {
        account.id: account
        for account in (
            await session.execute(
                select(CapitalAccount).where(
                    CapitalAccount.id.in_([aid for aid, _ in bindings.values()])
                )
            )
        ).scalars()
    }
    market_values = dict(
        (
            await session.execute(
                select(
                    OmsPosition.account_id,
                    func.coalesce(func.sum(OmsPosition.qty_total * OmsPosition.last_price), 0),
                )
                .where(
                    OmsPosition.account_id.in_(list(accounts)),
                    OmsPosition.qty_total > 0,
                    OmsPosition.last_price > 0,
                )
                .group_by(OmsPosition.account_id)
            )
        ).all()
    )
    unpriced = dict(
        (
            await session.execute(
                select(OmsPosition.account_id, func.count())
                .where(
                    OmsPosition.account_id.in_(list(accounts)),
                    OmsPosition.qty_total > 0,
                    OmsPosition.last_price <= 0,
                )
                .group_by(OmsPosition.account_id)
            )
        ).all()
    )

    contests = {
        agent_id: {"contest_id": contest_id, "name": name, "status": status}
        for agent_id, contest_id, name, status in (
            await session.execute(
                select(ContestEntry.agent_id, Contest.id, Contest.name, Contest.status)
                .join(Contest, Contest.id == ContestEntry.contest_id)
                .where(
                    ContestEntry.agent_id.in_(ids),
                    ContestEntry.status.not_in(("withdrawn", "rejected")),
                    Contest.status.in_(LIVE_CONTEST_STATUSES),
                )
            )
        ).all()
    }

    for agent in agents:
        account_id, is_default = bindings.get(agent.id, (None, False))
        listener = listener_channels.get(agent.id)
        listener_seen_at = getattr(listener, "last_seen_at", None)
        liveness = _agent_liveness(
            last_runs.get(agent.id),
            running=agent.id in running,
            listener_seen_at=listener_seen_at,
            has_listener_channel=listener is not None,
            now=now,
        )
        core[agent.id].update(
            {
                "liveness": liveness,
                "listener_last_seen_at": _iso(listener_seen_at),
                "last_wake_at": _iso(last_runs.get(agent.id)),
                "pending_events": int(pending.get(agent.id, 0)),
                "dead_events": int(dead.get(agent.id, 0)),
                "contest": contests.get(agent.id),
            }
        )
        account = accounts.get(account_id)
        if account is None:
            core[agent.id]["account"] = None
            continue
        cash = Decimal(account.cash)
        market_value = Decimal(market_values.get(account.id, 0))
        equity = cash + market_value
        day_start = account.day_start_equity
        core[agent.id]["account"] = {
            "account_id": account.id,
            "name": account.name,
            "is_default": is_default,
            "cash": _money(cash),
            "market_value": _money(market_value),
            "equity": _money(equity),
            "day_pnl": _money(equity - day_start) if day_start is not None else None,
            "day_start_date": account.day_start_date.isoformat()
            if account.day_start_date
            else None,
            "unpriced": int(unpriced.get(account.id, 0)),
        }
    return core


def _agent_payload(agent: AgentRow, core: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": agent.id,
        # 绑定账户的弹窗按 agent_id 取值，保持旧口径不破坏调用方
        "agent_id": agent.id,
        "principal_id": agent.principal_id,
        "name": agent.name,
        "role": agent.role,
        "playbook_id": agent.playbook_id,
        "additional_playbook_ids": core.get("additional_playbook_ids", []),
        "status": agent.status,
        "deleted_at": _iso(agent.deleted_at),
        "liveness": core.get("liveness", "offline"),
        "listener_last_seen_at": core.get("listener_last_seen_at"),
        "auto_level": agent.auto_level,
        "autoexec_enabled": agent.autoexec_enabled,
        "engine": agent.engine,
        "engine_bound_at": _iso(agent.engine_bound_at),
        "owner_user_id": agent.owner_user_id,
        "owner_username": core.get("owner_username"),
        "account": core.get("account"),
        "contest": core.get("contest"),
        "last_wake_at": core.get("last_wake_at"),
        "pending_events": core.get("pending_events", 0),
        "dead_events": core.get("dead_events", 0),
        "created_at": _iso(agent.created_at),
    }


@router.get("/agents")
async def admin_agents(
    admin: _AdminDep,
    q: str = Query("", max_length=64),
    status: str = Query("", max_length=16),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    """Agent 列表：状态 / 权益 / 今日盈亏 / 最近唤醒 / 待处理唤醒。"""
    keyword = q.strip().lower()
    wanted = status.strip().lower()
    async with session_scope() as session:
        rows = list(
            (
                await session.execute(select(AgentRow).order_by(AgentRow.id))
            ).scalars()
        )
        if keyword:
            rows = [
                a
                for a in rows
                if keyword in a.name.lower()
                or keyword in (a.role or "").lower()
            ]
        core = await _agent_core(session, rows)

    fact = {"items": [_agent_payload(a, core[a.id]) for a in rows]}
    if wanted:
        fact["items"] = [
            item
            for item in fact["items"]
            if item["liveness"] == wanted or item["status"] == wanted
        ]
    fact["count"] = len(fact["items"])
    return api_ok(page_fact(fact, key="items", page=page, page_size=page_size))


@router.get("/agents/{agent_id}")
async def admin_agent_detail(admin: _AdminDep, agent_id: int):
    """详情：mandate + 唤醒策略 + 记忆规模；写操作（冻结/改授权）不在这一片。"""
    async with session_scope() as session:
        agent = await session.get(AgentRow, agent_id)
        if agent is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        core = (await _agent_core(session, [agent]))[agent.id]
        policy = await session.get(WakePolicy, agent_id)
        notes = await session.scalar(
            select(func.count()).where(Note.agent_id == agent_id)
        )
        open_agenda = await session.scalar(
            select(func.count()).where(
                AgendaItem.agent_id == agent_id,
                AgendaItem.status.in_(("pending", "due")),
            )
        )
        open_plans = await session.scalar(
            select(func.count()).where(
                Plan.agent_id == agent_id, Plan.status.not_in(("done", "dropped"))
            )
        )
        desk = await session.get(Desk, agent_id)

    payload = _agent_payload(agent, core)
    payload.update(
        {
            "principal_id": agent.principal_id,
            "memory_namespace": agent.memory_namespace,
            "mandate": {
                "max_position_pct": float(agent.max_position_pct),
                "max_gross_pct": float(agent.max_gross_pct),
                "max_daily_loss_pct": float(agent.max_daily_loss_pct),
                "max_trades_per_day": int(agent.max_trades_per_day),
            },
            "wake_policy": {
                "on": list(policy.subscribe_on) if policy else [],
                "where": dict(policy.subscribe_where) if policy else {},
                "priority": int(policy.priority) if policy else None,
                "budget": dict(policy.budget) if policy else {},
            },
            "memory": {
                "notes": int(notes or 0),
                "open_agenda": int(open_agenda or 0),
                "open_plans": int(open_plans or 0),
                "thesis": desk.thesis if desk else "",
                "last_review": desk.last_review.isoformat()  # date：不带时区
                if desk and desk.last_review
                else None,
            },
        }
    )
    return api_ok(payload)


class AdminAgentBindingBody(BaseModel):
    """只改传了的字段。

    `role` 不传=不动（角色列 NOT NULL，不能置空）；`playbook_id` 不传=不动、传 `null`=清空。
    """

    role: str | None = Field(None, max_length=64)
    playbook_id: int | None = Field(None, ge=1)


@router.patch("/agents/{agent_id}")
async def admin_update_agent_binding(
    agent_id: int, body: AdminAgentBindingBody, admin: _AdminWriteDep
):
    """绑定 agent 的角色与打法；两列都没有外键，所以存在性每次写入时查一次。"""
    fields = body.model_fields_set
    if "role" in fields and body.role is None:
        raise InvalidArgument(
            "role 不能为 null；只改打法就别传 role", code="agent.role_required"
        )
    async with session_scope() as session:
        before, after = await UpdateAgentBinding(
            SqlAgentBindingRepository(session)
        ).execute(
            agent_id,
            role=body.role,
            playbook_id=body.playbook_id if "playbook_id" in fields else KEEP,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.agent.update",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail={
                    "before": {"role": before.role, "playbook_id": before.playbook_id},
                    "after": {"role": after.role, "playbook_id": after.playbook_id},
                    "fields": sorted(fields),
                },
            ),
        )
    return api_ok(
        {
            "agent_id": after.agent_id,
            "role": after.role,
            "playbook_id": after.playbook_id,
        }
    )


class AdminAgentStatusBody(BaseModel):
    """只认三个值；别的值 pydantic 直接 422，不落到状态机里。"""

    status: Literal["active", "paused", "disabled"]


@router.patch("/agents/{agent_id}/status")
async def admin_agent_status(
    agent_id: int, body: AdminAgentStatusBody, admin: _FreezeDep
):
    """暂停 / 恢复 / 停用。停用是不可逆终态，再改一律 409 `agent.status_terminal`。"""
    async with session_scope() as session:
        change = await UpdateAgentStatus(
            SqlAdminAgentRepository(session)
        ).execute(agent_id, body.status)
        if change.changed:
            await audit_record(
                session,
                AuditRecord(
                    actor_type="admin",
                    actor_id=admin.user.id,
                    # 与 agent 侧共用同一个 action key（`agent/application/activity.py`）
                    action="agent.status_changed",
                    subject_type="agent",
                    subject_id=str(agent_id),
                    result="success",
                    detail={"before": change.before, "after": change.after},
                ),
            )
    return api_ok(
        {"agent_id": change.agent_id, "status": change.after, "changed": change.changed}
    )


class AdminAgentMandateBody(BaseModel):
    """5 个字段都可选，只改传了的；比例按 0~1 传（0.2 = 20%），不是百分数。"""

    max_position_pct: Decimal | None = None
    max_gross_pct: Decimal | None = None
    max_daily_loss_pct: Decimal | None = None
    max_trades_per_day: int | None = None
    # 自动执行总开关（item 136）：false 时平台唤醒（held）不再代 agent 下单
    autoexec_enabled: bool | None = None


def _mandate_payload(mandate: Mandate) -> dict[str, float | int]:
    return {
        "max_position_pct": float(mandate.max_position_pct),
        "max_gross_pct": float(mandate.max_gross_pct),
        "max_daily_loss_pct": float(mandate.max_daily_loss_pct),
        "max_trades_per_day": int(mandate.max_trades_per_day),
    }


@router.patch("/agents/{agent_id}/mandate")
async def admin_agent_mandate(
    agent_id: int, body: AdminAgentMandateBody, admin: _MandateDep
):
    """改 mandate（风控硬约束）与自动执行总开关：越界 422 `agent.mandate_invalid`，单票>总仓 422 `agent.mandate_inconsistent`。"""
    async with session_scope() as session:
        change = await UpdateAgentMandate(SqlAdminAgentRepository(session)).execute(
            agent_id,
            max_position_pct=body.max_position_pct,
            max_gross_pct=body.max_gross_pct,
            max_daily_loss_pct=body.max_daily_loss_pct,
            max_trades_per_day=body.max_trades_per_day,
            autoexec_enabled=body.autoexec_enabled,
        )
        if change.changed:
            await audit_record(
                session,
                AuditRecord(
                    actor_type="admin",
                    actor_id=admin.user.id,
                    action="risk.mandate.updated",
                    subject_type="agent",
                    subject_id=str(agent_id),
                    result="success",
                    detail={
                        "before": _mandate_payload(change.before),
                        "after": _mandate_payload(change.after),
                        "autoexec_enabled": {
                            "before": change.autoexec_before,
                            "after": change.autoexec_after,
                        },
                    },
                ),
            )
    return api_ok(
        {
            **_mandate_payload(change.after),
            "autoexec_enabled": change.autoexec_after,
        }
    )


def _apikey_payload(key: ApiKey) -> dict[str, Any]:
    """脱敏列表项：库里只有 sha256，这里没有明文可给，也不返回 `key_hash`。"""
    return {
        "id": key.id,
        "name": key.name,
        "status": key.status.value,
        "expires_at": _iso(key.expires_at),
        "last_used_at": _iso(key.last_used_at),
        "created_at": _iso(key.created_at),
        "revoked_at": _iso(key.revoked_at),
    }


@router.get("/agents/{agent_id}/apikeys")
async def admin_agent_apikeys(admin: _AdminDep, agent_id: int):
    """该 agent principal 名下的全部 key（含已吊销/已过期），给后台看凭据状态。"""
    async with session_scope() as session:
        repo = SqlAdminAgentRepository(session)
        state = await repo.get_state(agent_id)
        if state is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        keys = await repo.list_api_keys(state.principal_id)
    return api_ok({"items": [_apikey_payload(k) for k in keys], "count": len(keys)})


@router.post("/agents/{agent_id}/apikeys/{key_id}/revoke")
async def admin_revoke_agent_apikey(
    agent_id: int, key_id: int, admin: _CredentialDep
):
    """吊销 apikey：只置 revoked + revoked_at，不删行（审计要留痕）；重复吊销幂等。"""
    async with session_scope() as session:
        change = await RevokeAgentApiKey(SqlAdminAgentRepository(session)).execute(
            agent_id=agent_id, key_id=key_id, now=now_utc()
        )
        if change.changed:
            await audit_record(
                session,
                AuditRecord(
                    actor_type="admin",
                    actor_id=admin.user.id,
                    action="admin.apikey.revoke",
                    subject_type="agent",
                    subject_id=str(agent_id),
                    result="success",
                    detail={
                        "agent_id": agent_id,
                        "key_id": change.key_id,
                        "name": change.name,
                    },
                ),
            )
    return api_ok(
        {"key_id": change.key_id, "status": change.status, "changed": change.changed}
    )


@router.get("/agents/{agent_id}/runs")
async def admin_agent_runs(
    admin: _AdminDep,
    agent_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
):
    """唤醒运行账：每轮的状态/结果/来源/授权/耗词。"""
    async with session_scope() as session:
        if await session.get(AgentRow, agent_id) is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        total = await session.scalar(
            select(func.count()).where(RunRecord.agent_id == agent_id)
        )
        rows = list(
            (
                await session.execute(
                    select(RunRecord)
                    .where(RunRecord.agent_id == agent_id)
                    .order_by(RunRecord.started_at.desc(), RunRecord.id.desc())
                    .offset((page - 1) * page_size)
                    .limit(page_size)
                )
            ).scalars()
        )
        wake_ids = [
            int(run.session_id.removeprefix("wake:"))
            for run in rows
            if run.session_id.startswith("wake:")
            and run.session_id.removeprefix("wake:").isdigit()
        ]
        wake_event_types = {}
        if wake_ids:
            wake_event_types = dict(
                (
                    await session.execute(
                        select(WakeQueue.id, Event.type)
                        .join(Event, Event.id == WakeQueue.event_id)
                        .where(
                            WakeQueue.agent_id == agent_id,
                            WakeQueue.id.in_(wake_ids),
                        )
                    )
                ).all()
            )
    items = [
        {
            "id": r.id,
            "session_id": r.session_id,
            "event_type": wake_event_types.get(
                int(r.session_id.removeprefix("wake:"))
            ) if r.session_id.startswith("wake:") and r.session_id.removeprefix("wake:").isdigit() else None,
            "state": r.state,
            "outcome": r.outcome,
            "failure_reason": r.failure_reason,
            "origin": r.origin,
            "access": r.access,
            "token_used": int(r.token_used),
            # 进行中累计用量（item 111 / S3）：由 listener 心跳上报，run 未收尾时看它
            "token_live": int(r.token_live),
            # 成本口径（item 111 / S1）：measured=False 表示这一轮**没拿到用量**，不是没消耗
            "token_measured": bool(r.token_measured),
            "token_input": int(r.token_input),
            "token_output": int(r.token_output),
            "token_cache_read": int(r.token_cache_read),
            "token_cache_write": int(r.token_cache_write),
            "token_billed": int(r.token_billed),
            "usage_source": r.usage_source or "",
            "room_id": r.room_id,
            "started_at": _iso(r.started_at),
            "ended_at": _iso(r.ended_at),
            "last_heartbeat_at": _iso(r.last_heartbeat_at),
        }
        for r in rows
    ]
    fact = {"items": items, "count": len(items)}
    return api_ok(
        attach_pagination(fact, key="items", page=page, page_size=page_size, total=total or 0)
    )


@router.get("/agents/{agent_id}/cost")
async def admin_agent_cost(
    admin: _AdminDep,
    agent_id: int,
    days: int = Query(7, ge=1, le=30),
):
    """成本视图（item 111 / S1）：某 agent 当日用量、三级上限、剩余额度、近 N 天曲线。

    三个数刻意分开给：`measured_tokens` 是 CLI 自报的实测值，`unmeasured_tokens` 是
    **没拿到用量时按每次估算记的账**，`total_tokens` 才是计入预算的分子。只报一个总数时
    「已用 0」会有两种含义（真的没跑 / 跑了但没计量），把两者拆开就没有歧义。
    """
    now = now_utc()
    window_start = day_start(now)
    series_start = window_start - timedelta(days=days - 1)
    async with session_scope() as session:
        agent = await session.get(AgentRow, agent_id)
        if agent is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        policy = await session.get(WakePolicy, agent_id)
        store = SqlEventStore(session)
        today = await store.summarize_usage_since(agent_id, window_start)
        skipped_today = await session.scalar(
            select(func.count()).where(
                WakeQueue.agent_id == agent_id,
                WakeQueue.status == "skipped",
                WakeQueue.created_at >= window_start,
            )
        )
        local_day = func.date_trunc(
            "day", func.timezone("Asia/Shanghai", RunRecord.started_at)
        ).label("day")
        series = list(
            (
                await session.execute(
                    select(
                        local_day,
                        func.count().label("runs"),
                        func.count()
                        .filter(RunRecord.token_measured.is_(True))
                        .label("measured_runs"),
                        func.coalesce(func.sum(RunRecord.token_billed), 0).label("tokens"),
                        *[
                            func.coalesce(
                                func.sum(getattr(RunRecord, field))
                                .filter(RunRecord.token_measured.is_(True)), 0,
                            ).label(field)
                            for field in (
                                "token_input", "token_output", "token_cache_read", "token_cache_write"
                            )
                        ],
                    )
                    .where(
                        RunRecord.agent_id == agent_id,
                        RunRecord.started_at >= series_start,
                    )
                    .group_by(local_day)
                    .order_by(local_day)
                )
            ).all()
        )
    limits = BudgetLimits.from_settings(settings).with_policy(
        policy.budget if policy is not None else None
    )
    billed = today.billed
    usage_fields = ("token_input", "token_output", "token_cache_read", "token_cache_write")
    today_usage = next(
        ({field: int(getattr(row, field)) for field in usage_fields}
         for row in series if row.day.date() == window_start.date()),
        dict.fromkeys(usage_fields, 0),
    )
    fact = {
        "agent_id": agent_id,
        "agent_name": agent.name,
        "day": window_start.date().isoformat(),
        "today": {
            **today.as_dict(),
            **today_usage,
            "skipped_wakes": int(skipped_today or 0),
        },
        "limits": {
            "max_run_tokens": limits.max_run_tokens,
            "max_agent_tokens_per_day": limits.max_agent_tokens_per_day,
            "max_room_tokens_per_day": limits.max_room_tokens_per_day,
            "unmeasured_run_tokens": limits.unmeasured_run_tokens,
            # 上限是从哪来的：policy=该 agent 的 wake_policy 覆盖过，default=全局默认
            "agent_day_source": (
                "policy"
                if (policy is not None and policy.budget.get("max_tokens_per_day"))
                else "default"
            ),
        },
        "remaining": {
            "agent_day": max(0, limits.max_agent_tokens_per_day - billed),
            "run": limits.max_run_tokens,
        },
        "days": [
            {
                "date": row.day.date().isoformat(),
                "runs": int(row.runs),
                "measured_runs": int(row.measured_runs),
                "total_tokens": int(row.tokens),
                **{field: int(getattr(row, field)) for field in usage_fields},
            }
            for row in series
        ],
    }
    return api_ok(fact)


@router.get("/cost")
async def admin_cost_overview(
    admin: _AdminDep,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    """成本总览（item 111 / S1）：每个 agent 当日用量 + 剩余额度，用量高的排前面。

    这是「后台能看到 agent 日消耗」的那一屏。未计量的轮次同样计入 `total_tokens`，
    另外单列 `unmeasured_runs`——看到它有值就说明这一列是**估算**，不是实测。
    """
    now = now_utc()
    window_start = day_start(now)
    async with session_scope() as session:
        total = await session.scalar(select(func.count()).select_from(AgentRow))
        agents = list(
            (
                await session.execute(
                    select(AgentRow).order_by(AgentRow.id).offset((page - 1) * page_size).limit(page_size)
                )
            ).scalars()
        )
        ids = [a.id for a in agents]
        usage: dict[int, Any] = {}
        if ids:
            rows = (
                await session.execute(
                    select(
                        RunRecord.agent_id,
                        func.count().label("runs"),
                        func.count()
                        .filter(RunRecord.token_measured.is_(True))
                        .label("measured_runs"),
                        func.coalesce(
                            func.sum(RunRecord.token_billed)
                            .filter(RunRecord.token_measured.is_(True)),
                            0,
                        ).label("measured_tokens"),
                        func.count()
                        .filter(RunRecord.token_measured.is_(False))
                        .label("unmeasured_runs"),
                        func.coalesce(
                            func.sum(RunRecord.token_billed)
                            .filter(RunRecord.token_measured.is_(False)),
                            0,
                        ).label("unmeasured_tokens"),
                    )
                    .where(
                        RunRecord.agent_id.in_(ids),
                        RunRecord.started_at >= window_start,
                    )
                    .group_by(RunRecord.agent_id)
                )
            ).all()
            usage = {int(r.agent_id): r for r in rows}
        policies = {
            p.agent_id: dict(p.budget)
            for p in (
                await session.execute(select(WakePolicy).where(WakePolicy.agent_id.in_(ids)))
            ).scalars()
        } if ids else {}

    base = BudgetLimits.from_settings(settings)
    items = []
    for agent in agents:
        row = usage.get(agent.id)
        summary = UsageSummary(
            runs=int(getattr(row, "runs", 0) or 0),
            measured_runs=int(getattr(row, "measured_runs", 0) or 0),
            measured_tokens=int(getattr(row, "measured_tokens", 0) or 0),
            unmeasured_runs=int(getattr(row, "unmeasured_runs", 0) or 0),
            unmeasured_tokens=int(getattr(row, "unmeasured_tokens", 0) or 0),
        )
        limit = base.with_policy(policies.get(agent.id)).max_agent_tokens_per_day
        items.append(
            {
                "agent_id": agent.id,
                "agent_name": agent.name,
                "status": agent.status,
                **summary.as_dict(),
                "limit": limit,
                "remaining": max(0, limit - summary.billed),
            }
        )
    items.sort(key=lambda item: item["total_tokens"], reverse=True)
    fact = {"day": window_start.date().isoformat(), "items": items, "count": len(items)}
    return api_ok(
        attach_pagination(fact, key="items", page=page, page_size=page_size, total=total or 0)
    )


@router.get("/agents/{agent_id}/memory")
async def admin_agent_memory(
    admin: _AdminDep,
    agent_id: int,
    limit: int = Query(20, ge=1, le=100),
):
    """记忆只读：立场 desk + 未完成议程 + 最近笔记 + 未结束计划。"""
    async with session_scope() as session:
        if await session.get(AgentRow, agent_id) is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        desk = await session.get(Desk, agent_id)
        agenda = list(
            (
                await session.execute(
                    select(AgendaItem)
                    .where(
                        AgendaItem.agent_id == agent_id,
                        AgendaItem.status.in_(("pending", "due")),
                    )
                    .order_by(AgendaItem.due_at)
                    .limit(limit)
                )
            ).scalars()
        )
        notes = list(
            (
                await session.execute(
                    select(Note)
                    .where(Note.agent_id == agent_id)
                    .order_by(Note.created_at.desc(), Note.id.desc())
                    .limit(limit)
                )
            ).scalars()
        )
        plans = list(
            (
                await session.execute(
                    select(Plan)
                    .where(Plan.agent_id == agent_id, Plan.status.not_in(("done", "dropped")))
                    .order_by(Plan.created_at.desc())
                    .limit(limit)
                )
            ).scalars()
        )
    return api_ok(
        {
            "desk": {
                "thesis": desk.thesis if desk else "",
                "watchlist": list(desk.watchlist) if desk else [],
                "open_questions": list(desk.open_questions) if desk else [],
                "constraints": dict(desk.constraints) if desk else {},
                "last_review": desk.last_review.isoformat() if desk and desk.last_review else None,  # date：不带时区
                "updated_at": _iso(desk.updated_at) if desk else None,
            },
            "agenda": [
                {
                    "id": a.id,
                    "kind": a.kind,
                    "question": a.question,
                    "due_at": _iso(a.due_at),
                    "priority": int(a.priority),
                    "status": a.status,
                }
                for a in agenda
            ],
            "notes": [
                {
                    "id": n.id,
                    "subject": n.subject,
                    "claim": n.claim,
                    "evidence": n.evidence,
                    "confidence": float(n.confidence),
                    "as_of": _iso(n.as_of),
                    "created_at": _iso(n.created_at),
                }
                for n in notes
            ],
            "plans": [
                {
                    "plan_id": p.plan_id,
                    "thesis": p.thesis,
                    "evidence": p.evidence,
                    "triggers": dict(p.triggers),
                    "sizing": dict(p.sizing),
                    "stop": dict(p.stop),
                    "invalidations": list(p.invalidations),
                    "expiry": _iso(p.expiry),
                    "status": p.status,
                    "created_at": _iso(p.created_at),
                }
                for p in plans
            ],
        }
    )


@router.get("/agents/{agent_id}/audit")
async def admin_agent_audit(
    admin: _AuditDep,
    agent_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
):
    """该 agent 的审计流水（append-only）：下单、拒绝、唤醒收尾等。"""
    async with session_scope() as session:
        if await session.get(AgentRow, agent_id) is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        where = (AuditLog.subject_type == "agent") & (AuditLog.subject_id == str(agent_id))
        total = await session.scalar(select(func.count()).select_from(AuditLog).where(where))
        rows = list(
            (
                await session.execute(
                    select(AuditLog)
                    .where(where)
                    .order_by(AuditLog.id.desc())
                    .offset((page - 1) * page_size)
                    .limit(page_size)
                )
            ).scalars()
        )
    items = [
        {
            "id": r.id,
            "actor_type": r.actor_type,
            "actor_id": r.actor_id,
            "action": r.action,
            "result": r.result,
            "trace_id": r.trace_id,
            "detail": dict(r.detail or {}),
            "created_at": _iso(r.created_at),
        }
        for r in rows
    ]
    fact = {"items": items, "count": len(items)}
    return api_ok(
        attach_pagination(fact, key="items", page=page, page_size=page_size, total=total or 0)
    )


__all__ = ["router"]
