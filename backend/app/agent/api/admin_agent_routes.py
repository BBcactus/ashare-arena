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
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy import and_, func, select
from sqlalchemy.orm import undefer

from app.agent.application.admin_agent_ops import (
    CapabilitiesChange,
    RevokeAgentApiKey,
    UpdateAgentCapabilities,
    UpdateAgentMandate,
    UpdateAgentStatus,
)
from app.agent.application.admin_binding import KEEP, UpdateAgentBinding
from app.agent.application.autonomy import (
    AUDIT_ACTION_CATEGORY,
    CATEGORY_LABELS,
    CATEGORY_NOTES,
    CATEGORY_SWITCH,
    GAPS,
    SCHEDULE_EVENT_CATEGORY,
    SWITCHES,
    SwitchKey,
    category_of_action,
    category_of_event,
    normalize_category,
    plan_strategy_write,
    summarize_audit,
    summarize_event,
)
from app.agent.application.commitments import ListCommitments
from app.agent.application.disciplines import ListDisciplines, diagnose_disciplines
from app.agent.application.memory_files import ReadMemoryFile
from app.agent.application.memory_graph import GetMemoryGraph
from app.agent.application.outputs import ListOutputs, ReadOutput
from app.agent.application.tasks import ListAllTasks
from app.agent.domain.outputs import OUTPUT_KINDS
from app.agent.domain.permission_mode import permission_mode_state, validate_permission_mode
from app.agent.domain.tool_capabilities import tool_item as _tool_item
from app.agent.infrastructure.admin_agent_repository import SqlAdminAgentRepository
from app.agent.infrastructure.admin_binding_repository import SqlAgentBindingRepository
from app.agent.infrastructure.commitment_repository import (
    SqlCommitmentEvidenceRepository,
)
from app.agent.infrastructure.models import AgendaItem, Desk, Note, Plan
from app.agent.infrastructure.output_store import OutputFileStore
from app.agent.infrastructure.permission_mode import (
    get_permission_mode,
    set_permission_mode,
)
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.agent.infrastructure.task_repository import SqlAgentTaskRepository
from app.agent.infrastructure.web_gate import is_web_allowed, set_web_allowed
from app.competition.infrastructure.models import Contest, ContestEntry
from app.core.config import settings
from app.identity.api.admin_deps import require_admin
from app.identity.application.agents import DEFAULT_SUBSCRIPTIONS
from app.identity.application.capability_upgrade import ListCapabilityUpgrades
from app.identity.application.presence import (
    LISTENER_CONFLICT_VISIBLE_SECONDS,
    ONLINE_TTL_SECONDS,
    is_online,
    local_state_summary,
)
from app.identity.application.preset_subscriptions import DescribeAgentPresets
from app.identity.domain.admin import AdminPrincipal
from app.identity.domain.models import ApiKey, Mandate
from app.identity.infrastructure.capability_upgrade_repository import (
    SqlCapabilityUpgradeRepository,
)
from app.identity.infrastructure.models import Agent as AgentRow
from app.identity.infrastructure.models import AgentPlaybookLink as AgentPlaybookLinkRow
from app.identity.infrastructure.models import UserAccount as UserAccountRow
from app.identity.infrastructure.role_catalog import SqlRoleCatalog
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.audit.actions import action_label
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import audit_where, list_audit
from app.shared.audit.store import record as audit_record
from app.shared.events.application.subscription import available_event_types, with_covered_by
from app.shared.events.domain.budget import BudgetLimits, day_start
from app.shared.events.domain.catalog import EVENT_LABELS
from app.shared.events.domain.usage import UsageSummary
from app.shared.events.infrastructure.models import (
    Event,
    NewsBatchEvent,
    RunRecord,
    WakePolicy,
    WakeQueue,
)
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.infra.models import AuditLog
from app.shared.kernel.capabilities import (
    CAP_STRATEGY_WRITE,
    effective_capabilities,
    has_capability,
)
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.pagination import attach_pagination, clamp, page_fact
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.result import ok as _tool_ok
from app.shared.kernel.time import now_utc, to_beijing_iso
from app.trading.application import rules as rules_uc
from app.trading.infrastructure.models import (
    AgentAccountBinding,
    CapitalAccount,
    OmsPosition,
)
from app.trading.infrastructure.sql_repository import trading_repo_scope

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


async def _agent_core(session, agents: list[AgentRow]) -> dict[UUID, dict[str, Any]]:
    """一次批量取齐：归属人 / 最近唤醒 / 待处理唤醒 / 默认账户与权益 / 在赛比赛。

    返回 `{agent_id: 增量字段}`，调用方与基础字段合并。
    """
    ids = [a.id for a in agents]
    if not ids:
        return {}
    now = now_utc()
    core: dict[UUID, dict[str, Any]] = {i: {} for i in ids}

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
    identity_repo = SqlIdentityRepository(session)
    listener_channels = await identity_repo.list_channels(ids, kind="listener")
    # item 621：近 1 小时「多 listener 同时认领」的审计（只做可见提示，不是互斥锁）
    listener_conflicts = await identity_repo.latest_listener_conflicts(
        ids, since=now - timedelta(seconds=LISTENER_CONFLICT_VISIBLE_SECONDS)
    )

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
    bindings: dict[UUID, tuple[UUID, bool]] = {}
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
        local = local_state_summary(getattr(listener, "local_state", None))
        conflict = listener_conflicts.get(agent.id) or {}
        conflict_at = conflict.get("at")
        conflict_peers = conflict.get("peers")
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
                # item 621：listener 自报的本机只读状态（老 listener 不报 → 空列表）
                "memory_conflicts": local["memory_conflicts"],
                "local_tools": local["local_tools"],
                "local_state_reported_at": local["local_state_reported_at"],
                "listener_conflict_at": _iso(conflict_at)
                if isinstance(conflict_at, datetime)
                else None,
                "listener_conflict_peers": [str(item) for item in conflict_peers]
                if isinstance(conflict_peers, list)
                else [],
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
        # item 621：本机冲突/自建工具/多 listener 提示（只读；没有上报过就是空）
        "memory_conflicts": core.get("memory_conflicts", []),
        "local_tools": core.get("local_tools", []),
        "local_state_reported_at": core.get("local_state_reported_at"),
        "listener_conflict_at": core.get("listener_conflict_at"),
        "listener_conflict_peers": core.get("listener_conflict_peers", []),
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
                await session.execute(select(AgentRow).order_by(AgentRow.created_at, AgentRow.id))
            ).scalars()
        )
        if keyword:
            rows = [
                a
                for a in rows
                if keyword == str(a.id) or keyword in a.name.lower()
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
async def admin_agent_detail(admin: _AdminDep, agent_id: UUID):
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
        permission_mode = await get_permission_mode(session, agent_id)

    payload = _agent_payload(agent, core)
    payload["permission_mode"] = permission_mode_state(agent.engine, permission_mode)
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


@router.get("/agents/{agent_id}/capability-upgrades")
async def admin_agent_capability_upgrades(admin: _AdminDep, agent_id: UUID):
    """该 agent 的平台能力升级记录（skill / listener 版本变化，只读；不含首次基线）。

    只读、权限点 `agent:agent:read`；agent 不存在 404 `agent.not_found`，不泄露存在性。
    """
    async with session_scope() as session:
        agent = await session.get(AgentRow, agent_id)
        if agent is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        items = await ListCapabilityUpgrades(
            SqlCapabilityUpgradeRepository(session)
        ).execute(agent_id=agent.id)
    return api_ok({"agent_id": str(agent.id), "items": items, "count": len(items)})


@router.get("/agents/{agent_id}/rules")
async def admin_agent_rules(admin: _AdminDep, agent_id: UUID):
    """agent 的交易规则（只读）。

    规则分 `source=agent`（agent 经 `rule_add` 自设）与 `source=owner`（owner 在用户端
    设置、可改可撤）；后台不提供改/删，只做感知：账户被拒单（`rule.*`）时能看到
    撞了哪条规则。
    """
    async with session_scope() as session:
        agent = await session.get(AgentRow, agent_id)
        if agent is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        agent_uuid = agent.id
    async with trading_repo_scope() as repo:
        rules = await rules_uc.list_rules(repo, agent_id=agent_uuid)
    return api_ok({"agent_id": agent_uuid, **rules_uc.rules_payload(rules)})


@router.get("/agents/{agent_id}/disciplines")
async def admin_agent_disciplines(admin: _AdminDep, agent_id: UUID):
    """纪律/习惯只读诊断：作用范围、出处、引用规则状态与最近复核结果。

    与记忆图谱同口径，只展示结构化纪律记录与审计聚合，不返回聊天转储，也不提供
    改/撤操作——纪律归 agent 与 owner，后台只做诊断感知。
    """
    async with session_scope() as session:
        if await session.get(AgentRow, agent_id) is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        fact = await ListDisciplines(SqlAgentRepository(session)).execute(agent_id)
        logs: list[dict[str, Any]] = []
        for action in ("memory.scene_prepare", "memory.prepare_check"):
            logs.extend(
                await list_audit(session, action=action, detail_agent_id=str(agent_id), limit=200)
            )
    logs = [log for log in logs if str((log.get("detail") or {}).get("agent_id")) == str(agent_id)]
    async with trading_repo_scope() as repo:
        rules = await rules_uc.list_rules(repo, agent_id=agent_id)
    fact = diagnose_disciplines(fact, rules=rules, audit_logs=logs)
    return api_ok({"agent_id": agent_id, **fact})


class AdminAgentBindingBody(BaseModel):
    """只改传了的字段。

    `role` 不传=不动（角色列 NOT NULL，不能置空）；`playbook_id` 不传=不动、传 `null`=清空。
    """

    role: str | None = Field(None, max_length=64)
    playbook_id: int | None = Field(None, ge=1)


@router.patch("/agents/{agent_id}")
async def admin_update_agent_binding(
    agent_id: UUID, body: AdminAgentBindingBody, admin: _AdminWriteDep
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


@router.get("/agents/{agent_id}/tools")
async def admin_agent_tools(admin: _AdminDep, agent_id: UUID):
    """这个 agent 的工具清单（工具全放开 · S1）。

    口径与 MCP `tools/list` 一致：**全部已注册工具都可见**，不再按角色能力过滤。
    `counts.hidden`/`locked` 恒为 0、`strategy_config_enabled` 恒为 true——字段保留只为
    前端旧版本照常渲染（S5 再删）。「看得见」不等于「放得开」：非交易角色开仓仍被
    `role.trading_disabled` 拒、账户归属仍在 trading 用例里判。

    不调 MCP 的 `/agent/me`：后台要的是「按库里当前状态算」，不是「按某个 apikey 算」。
    """
    # 延迟导入：mcp_server 模块会拉起全部工具模块，模块级导入会和 api 层成环。
    from app.agent.api.mcp_server import registered_tools

    async with session_scope() as session:
        agent = await session.get(AgentRow, agent_id)
        if agent is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        gate = await SqlRoleCatalog(session).role_gate(agent.role)
        role = agent.role
        raw_override = agent.capabilities_override
        override = [str(item) for item in raw_override] if isinstance(raw_override, list) else None
        channels = await SqlIdentityRepository(session).list_channels(
            [agent_id], kind="listener"
        )

    local = local_state_summary(getattr(channels.get(agent_id), "local_state", None))
    role_capabilities = list(gate.capabilities) if gate is not None else ["*"]
    trading_enabled = gate.trading_enabled if gate is not None else True
    capabilities = effective_capabilities(tuple(role_capabilities), override)
    tools = [{**_tool_item(tool), "visible": True} for tool in registered_tools()]
    return api_ok(
        {
            "agent_id": agent_id,
            "role": role,
            "trading_enabled": trading_enabled,
            "role_capabilities": role_capabilities,
            "capabilities": list(capabilities),
            "capabilities_source": "agent" if override is not None else "role",
            "capabilities_override": override,
            "strategy_config_enabled": True,
            "counts": {
                "registered": len(tools),
                "visible": len(tools),
                "locked": 0,
                "hidden": 0,
            },
            "tools": tools,
            "visible": tools,
            "locked": [],
            "hidden": [],
            # item 621：本机 `tools/` 自建工具（listener 心跳只报文件名/大小/时间；
            # 后台只读展示，不下载、不执行）；老 listener 未上报时为空 + null。
            "local_tools": local["local_tools"],
            "local_tools_reported_at": local["local_state_reported_at"],
        }
    )


class AdminAgentCapabilitiesBody(BaseModel):
    """整份能力集替换；`null` = 删除覆盖、回到跟随角色。

    与 `PATCH /agents/{id}` 一样要求「显式传」：把 null 当默认值会让「漏传字段」
    静默清掉一个 agent 的覆盖，这类事故比多一个 400 难查得多。
    """

    capabilities_override: list[str] | None = Field(
        default=None, description="整份能力集；null = 跟随角色"
    )


@router.patch("/agents/{agent_id}/capabilities")
async def admin_agent_capabilities(
    agent_id: UUID, body: AdminAgentCapabilitiesBody, admin: _AdminWriteDep
):
    """只给**单个 agent** 覆盖能力（item 274 片5），不影响同角色的其它 agent。"""
    if "capabilities_override" not in body.model_fields_set:
        raise InvalidArgument(
            "要显式传 capabilities_override；null 表示回到跟随角色",
            code="agent.capabilities_required",
        )
    async with session_scope() as session:
        change: CapabilitiesChange = await UpdateAgentCapabilities(
            SqlAdminAgentRepository(session), SqlEventStore(session)
        ).execute(agent_id, body.capabilities_override)
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.agent.capabilities",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail={
                    "before": change.before,
                    "after": change.after,
                    "changed": change.changed,
                },
            ),
        )
    return api_ok(
        {
            "agent_id": change.agent_id,
            "capabilities_override": change.after,
            "changed": change.changed,
        }
    )


@router.get("/agents/{agent_id}/subscriptions")
async def admin_agent_subscriptions(admin: _AdminDep, agent_id: UUID):
    """结构化订阅：唤醒策略的 on/where/priority/budget + 每个模式的来源与是否默认。

    数据本来就在详情响应的 `wake_policy` 里；单独一条是为了给「订阅」tab 一个稳定契约
    （详情页字段会随概览页演进，订阅页不该跟着改）。来源判定复用 `DescribeAgentPresets`，
    与 owner 端 `GET /my/agents/{id}/subscription` 同一份口径。

    `available_types` 与 owner 端同源（`shared.events.application.subscription`）——
    58 个事件的中文名/说明/分组/origin/default 与 `covered_by` 由后端算，前端不再镜像拼，
    否则「后端加了事件、前端没同步」会出现空窗（item 286-S2）。
    """
    async with session_scope() as session:
        agent = await session.get(AgentRow, agent_id)
        if agent is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        policy = await session.get(WakePolicy, agent_id)
        role, playbook_id = agent.role, agent.playbook_id
        on = [str(item) for item in (policy.subscribe_on or [])] if policy else []
        where = dict(policy.subscribe_where or {}) if policy else {}
        priority = int(policy.priority) if policy and policy.priority is not None else None
        budget = dict(policy.budget or {}) if policy else {}
        presets = await DescribeAgentPresets(SqlRoleCatalog(session)).execute(
            role=role, playbook_id=playbook_id, on=on
        )

    sources = presets["sources"]
    items = []
    for pattern in on:
        if pattern in sources.get("role", []):
            source = "role"
        elif pattern in sources.get("playbook", []):
            source = "playbook"
        else:
            source = "manual"
        items.append(
            {
                "pattern": pattern,
                "source": source,
                "default": pattern in DEFAULT_SUBSCRIPTIONS,
            }
        )
    return api_ok(
        {
            "agent_id": agent_id,
            "role": role,
            "playbook_id": playbook_id,
            "on": on,
            "where": where,
            "priority": priority,
            "budget": budget,
            "items": items,
            "available_types": with_covered_by(available_event_types(), on),
            "default_subscriptions": list(DEFAULT_SUBSCRIPTIONS),
            "role_preset": presets["role_preset"],
            "playbook_preset": presets["playbook_preset"],
            "suggested_subscriptions": presets["suggested_subscriptions"],
        }
    )


class AdminAgentStatusBody(BaseModel):
    """只认三个值；别的值 pydantic 直接 422，不落到状态机里。"""

    status: Literal["active", "paused", "disabled"]


@router.patch("/agents/{agent_id}/status")
async def admin_agent_status(
    agent_id: UUID, body: AdminAgentStatusBody, admin: _FreezeDep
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
    if change.changed and change.after == "active":
        from app.agent.application.chat_queue import advance_chat_queue_after_lifecycle

        await advance_chat_queue_after_lifecycle(agent_id)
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
    agent_id: UUID, body: AdminAgentMandateBody, admin: _MandateDep
):
    """改 mandate（风控硬约束）与自动执行总开关：越界 422 `agent.mandate_invalid`，单票>总仓 422 `agent.mandate_inconsistent`。"""
    async with session_scope() as session:
        change = await UpdateAgentMandate(
            SqlAdminAgentRepository(session), SqlEventStore(session)
        ).execute(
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
async def admin_agent_apikeys(admin: _AdminDep, agent_id: UUID):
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
    agent_id: UUID, key_id: int, admin: _CredentialDep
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


#: 唤醒终态：未写 outcome 的批次成员已不可能再被确认（区别于仍在排队/重试的 pending）。
_BATCH_TERMINAL_WAKE_STATUSES = frozenset(
    {"done", "dead", "discarded", "coalesced", "skipped"}
)


@router.get("/agents/{agent_id}/runs")
async def admin_agent_runs(
    admin: _AdminDep,
    agent_id: UUID,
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
                    .options(undefer(RunRecord.quiet_backlog))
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
            if run.session_id.startswith("wake:") and run.session_id.removeprefix("wake:").isdigit()
        ]
        wake_event_types = {}
        batch_counts: dict[str, dict[str, int]] = {}
        if wake_ids:
            counts = await session.execute(
                select(
                    NewsBatchEvent.wake_id,
                    NewsBatchEvent.outcome,
                    func.count(),
                    WakeQueue.status,
                )
                .join(WakeQueue, WakeQueue.id == NewsBatchEvent.wake_id)
                .where(
                    WakeQueue.agent_id == agent_id,
                    WakeQueue.item_receipts.is_(True),
                    WakeQueue.id.in_(wake_ids),
                )
                .group_by(
                    NewsBatchEvent.wake_id, NewsBatchEvent.outcome, WakeQueue.status
                )
            )
            for wake_id, outcome, count, status in counts:
                if outcome is not None:
                    key = outcome
                elif status in _BATCH_TERMINAL_WAKE_STATUSES:
                    # 死信/丢弃/已收尾等终态不会再重试：未确认成员不能永远显示「待确认」
                    key = "unconfirmed"
                else:
                    key = "pending"
                bucket = batch_counts.setdefault(f"wake:{wake_id}", {})
                bucket[key] = bucket.get(key, 0) + count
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
            "batch_outcomes": batch_counts.get(r.session_id),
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
            # ACP 实报的上下文快照：None = 未提供（前端显示「未提供」，绝不显示 0）
            "context_used": r.context_used,
            "context_size": r.context_size,
            "context_source": r.context_source,
            "context_updated_at": _iso(r.context_updated_at),
            "room_id": r.room_id,
            # 静默期未读普通事件补看账：这一轮附带了哪些 event_id、何时标记已读。
            "quiet_backlog": r.quiet_backlog,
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
    agent_id: UUID,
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
                                func.sum(getattr(RunRecord, field)).filter(
                                    RunRecord.token_measured.is_(True)
                                ),
                                0,
                            ).label(field)
                            for field in (
                                "token_input",
                                "token_output",
                                "token_cache_read",
                                "token_cache_write",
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
                    select(AgentRow).order_by(AgentRow.created_at, AgentRow.id).offset((page - 1) * page_size).limit(page_size)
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
            usage = {r.agent_id: r for r in rows}
        policies = (
            {
                p.agent_id: dict(p.budget)
                for p in (
                    await session.execute(select(WakePolicy).where(WakePolicy.agent_id.in_(ids)))
                ).scalars()
            }
            if ids
            else {}
        )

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
    agent_id: UUID,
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


@router.get("/agents/{agent_id}/memory/graph")
async def admin_agent_memory_graph(
    admin: _AdminDep,
    agent_id: UUID,
    status: Literal["active", "archived", "outdated", "superseded"] | None = Query(
        None, description="按状态过滤；缺省全部"
    ),
):
    """记忆图谱只读：`memory/<topic>.md` 主题节点 + `[[link]]`/related 互引边 + 标签聚合。

    解析走 `agent.domain.memory_graph`（与 `memory/search` 同一份 frontmatter 解析），
    前端不重复实现；正文不在节点里，点详情按 `path` 走 `/memory/file` 另取。
    """
    async with session_scope() as session:
        if await session.get(AgentRow, agent_id) is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        fact = await GetMemoryGraph(SqlAgentRepository(session)).execute(
            agent_id, status=status
        )
    return api_ok(fact)


@router.get("/agents/{agent_id}/memory/file")
async def admin_agent_memory_file(
    admin: _AdminDep,
    agent_id: UUID,
    path: str = Query(..., min_length=1, description="memory/**/*.md 等允许路径"),
):
    """记忆文件全文（图谱详情面板）；路径由 domain 归一，越界抛 `memory.invalid_path`。"""
    async with session_scope() as session:
        if await session.get(AgentRow, agent_id) is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        file = await ReadMemoryFile(SqlAgentRepository(session)).execute(agent_id, path)
    return api_ok({**file, "source": "server"})


@router.get("/agents/{agent_id}/commitments")
async def admin_agent_commitments(
    admin: _AdminDep,
    agent_id: UUID,
    limit: int = Query(20, ge=1, le=100),
):
    """该 agent 的跨轮承诺与每次履约证据（只读）。

    判定全部由 `ListCommitments` 复用用户端同一份 domain verdict；后台不另算一套，
    否则同一时刻用户看到「已完成」、后台看到「未证实」。
    """
    async with session_scope() as session:
        if await session.get(AgentRow, agent_id) is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        agents = SqlAgentRepository(session)
        fact = await ListCommitments(
            agents, SqlCommitmentEvidenceRepository(session)
        ).execute(agent_id=agent_id, owner_user_id=None, limit=limit)
    return api_ok(fact)


@router.get("/agents/{agent_id}/audit")
async def admin_agent_audit(
    admin: _AuditDep,
    agent_id: UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
):
    """该 agent 的审计流水（append-only）：下单、拒绝、唤醒收尾等。"""
    async with session_scope() as session:
        if await session.get(AgentRow, agent_id) is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        where = audit_where(subject_type="agent", subject_id=str(agent_id))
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


# ------------------------------------------------------------ 自主活动时间线


def _agent_audit_where(agent_id: UUID) -> Any:
    """agent 身份维度的审计过滤条件。

    `audit_where` 一个维度都没给时返回 `None`（全表）；这里 `actor_type` 和
    `actor_id` 都给了，`None` 分支不可达——但类型上要收口，否则每个调用点都得
    再判一次空。
    """
    where = audit_where(actor_type="agent", actor_id=str(agent_id))
    assert where is not None  # 上面两个维度齐全，不可达
    return where


def _autonomy_audit_item(row: AuditLog) -> dict[str, Any]:
    detail = dict(row.detail or {})
    return {
        "id": f"audit:{row.id}",
        "source": "audit",
        "at": _iso(row.created_at),
        "category": category_of_action(row.action) or "",
        "action": row.action,
        "action_label": action_label(row.action),
        "summary": summarize_audit(row.action, detail),
        "result": row.result,
        "trace_id": row.trace_id or "",
        "detail": detail,
    }


def _autonomy_event_item(row: Event) -> dict[str, Any]:
    payload = dict(row.payload or {})
    label = EVENT_LABELS.get(row.type)
    return {
        "id": f"event:{row.id}",
        "source": "event",
        "at": _iso(row.created_at),
        "category": category_of_event(row.type) or "",
        "action": row.type,
        "action_label": label.name if label is not None else row.type,
        "summary": summarize_event(row.type, payload),
        "result": "success",
        "trace_id": row.trace_id or "",
        "detail": payload,
    }


async def _autonomy_switches(session: Any, agent: AgentRow) -> list[dict[str, Any]]:
    """每个禁用开关当前是开还是关（值来自真正生效的那份配置）。"""
    gate = await SqlRoleCatalog(session).role_gate(agent.role)
    role_capabilities = list(gate.capabilities) if gate is not None else ["*"]
    raw_override = agent.capabilities_override
    override = [str(item) for item in raw_override] if isinstance(raw_override, list) else None
    capabilities = list(effective_capabilities(tuple(role_capabilities), override))
    web_allowed = await is_web_allowed(session, agent.id)
    enabled = {
        SwitchKey.WEB_ACCESS.value: web_allowed,
        SwitchKey.STRATEGY_WRITE.value: has_capability(capabilities, CAP_STRATEGY_WRITE),
    }
    return [
        {
            "key": spec.key,
            "label": spec.label,
            "scope": spec.scope,
            "description": spec.description,
            "categories": list(spec.categories),
            "enabled": enabled[spec.key],
        }
        for spec in SWITCHES
    ]


@router.get("/agents/{agent_id}/autonomy")
async def admin_agent_autonomy(
    admin: _AuditDep,
    agent_id: UUID,
    category: str | None = Query(
        None, description="memory / plan / rule / review / web / task / config；空=全部"
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
):
    """agent 的自主活动时间线：它自己写了什么、排了什么、查了什么。

    **两个已有信号源合并，不新造上报通道**（`application/autonomy.py` 的模块文档
    写了为什么）：

    - `audit_log` 里 `actor_type="agent"` + `actor_id=<agent>` 的写操作
      （记忆 / 笔记 / 产出 / 计划 / 交易台 / 议程 / 自选 / 节律 / 规则 / 派活 / 出网 /
      配置申请）；
    - 事件表里 `subject_type="agent"` + `subject_id=<agent>` 的节律事件
      （`schedule.trading_review` 复盘 / `schedule.housekeeping` 整理记忆）。

    `counts` 是全量分类计数（不是本页），筛选器的角标用它；`gaps` 是这条时间线
    **覆盖不到**的自主活动——「没有」和「没记」必须能分清。
    """
    wanted = normalize_category(category)
    if wanted is not None and wanted not in CATEGORY_LABELS:
        raise InvalidArgument(
            f"未知的活动分类 {category!r}；可选：{'/'.join(CATEGORY_LABELS)}",
            code="autonomy.invalid_category",
            detail={"categories": list(CATEGORY_LABELS)},
        )
    actions = [
        action
        for action, cat in AUDIT_ACTION_CATEGORY.items()
        if wanted is None or cat == wanted
    ]
    event_types = [
        event_type
        for event_type, cat in SCHEDULE_EVENT_CATEGORY.items()
        if wanted is None or cat == wanted
    ]
    safe_page, safe_size = clamp(page, page_size)
    offset = (safe_page - 1) * safe_size
    # 两个源各取前 offset+page_size 条再合并——只取一页会漏掉另一源更早的行。
    window = offset + safe_size

    async with session_scope() as session:
        agent = await session.get(AgentRow, agent_id)
        if agent is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        items: list[dict[str, Any]] = []
        counts: dict[str, int] = {value: 0 for value in CATEGORY_LABELS}
        if actions:
            where = and_(
                _agent_audit_where(agent_id),
                AuditLog.action.in_(actions),
            )
            for action, count in (
                await session.execute(
                    select(AuditLog.action, func.count())
                    .where(where)
                    .group_by(AuditLog.action)
                )
            ).all():
                cat = category_of_action(action)
                if cat is not None:
                    counts[cat] += int(count)
            items.extend(
                _autonomy_audit_item(row)
                for row in (
                    await session.execute(
                        select(AuditLog).where(where).order_by(AuditLog.id.desc()).limit(window)
                    )
                ).scalars()
            )
        if event_types:
            event_where = and_(
                Event.subject_type == "agent",
                Event.subject_id == str(agent_id),
                Event.type.in_(event_types),
            )
            for event_type, count in (
                await session.execute(
                    select(Event.type, func.count())
                    .where(event_where)
                    .group_by(Event.type)
                )
            ).all():
                cat = category_of_event(event_type)
                if cat is not None:
                    counts[cat] += int(count)
            items.extend(
                _autonomy_event_item(row)
                for row in (
                    await session.execute(
                        select(Event).where(event_where).order_by(Event.id.desc()).limit(window)
                    )
                ).scalars()
            )
        switches = await _autonomy_switches(session, agent)

    # 两个源按时间倒序合并；`at` 缺失的历史行排最后（不静默丢）。
    items.sort(key=lambda item: item["at"] or "", reverse=True)
    total = sum(counts.values())
    fact: dict[str, Any] = {
        "agent_id": str(agent_id),
        "items": items[offset : offset + safe_size],
        "category": wanted,
        "counts": counts,
        "categories": [
            {
                "value": value,
                "label": label,
                "note": CATEGORY_NOTES[value],
                "switch_key": CATEGORY_SWITCH.get(value),
                "count": counts[value],
            }
            for value, label in CATEGORY_LABELS.items()
        ],
        "switches": switches,
        "gaps": list(GAPS),
    }
    return api_ok(
        attach_pagination(
            fact, key="items", page=safe_page, page_size=safe_size, total=total
        )
    )


class AdminAutonomySwitchBody(BaseModel):
    """禁用/恢复一个自主活动开关。

    `enabled` 必须显式传：漏传当默认值会把一个 agent 的写能力静默关掉（或打开），
    这类事故比多一个 422 难查得多。
    """

    key: Literal["web_access", "strategy_write"] = Field(
        description="web_access=联网检索 / strategy_write=自主写操作"
    )
    enabled: bool = Field(description="true=恢复，false=禁用")


class AdminAgentWebAccessBody(BaseModel):
    """联网开关（与 owner 端 `PUT /my/agents/{id}/web-access` 同一份配置）。

    `StrictBool`：不接受 `"true"` / `1` —— 开关猜错方向比多一次 422 代价大。
    """

    allow_web: StrictBool


@router.put("/agents/{agent_id}/web-access")
async def admin_agent_web_access(
    agent_id: UUID, body: AdminAgentWebAccessBody, admin: _AdminWriteDep
):
    """管理端开关逐 agent 出网（`agent.allow_web`，默认开）。

    与 owner 端同一个配置行、同一份校验；管理端多出来的只是**审计口径**
    （`admin.agent.web_access`，能看出是管理员关的）。
    """
    async with session_scope() as session:
        agent = await session.get(AgentRow, agent_id)
        if agent is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        before = await is_web_allowed(session, agent.id)
        await set_web_allowed(
            session,
            agent.id,
            body.allow_web,
            updated_by=f"admin:{admin.user.id}",
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.agent.web_access",
                subject_type="agent",
                subject_id=str(agent.id),
                result="success",
                detail={"before": before, "after": body.allow_web},
            ),
        )
        await session.commit()
    return api_ok({"agent_id": str(agent_id), "allow_web": body.allow_web})


class AdminAgentPermissionModeBody(BaseModel):
    """逐 agent ACP 权限档位（与 owner 端同一配置与校验）；`mode=null` 清除。"""

    mode: str | None = Field(default=None, max_length=64)


@router.put("/agents/{agent_id}/permission-mode")
async def admin_agent_permission_mode(
    agent_id: UUID, body: AdminAgentPermissionModeBody, admin: _AdminWriteDep
):
    """管理端设置逐 agent 权限档位，provider-aware 校验并落审计。

    不支持的 provider（DSH 不广告权限模式）返回 422；不写 prompt、不放开交易硬闸。
    """
    async with session_scope() as session:
        agent = await session.get(AgentRow, agent_id)
        if agent is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        try:
            mode = validate_permission_mode(agent.engine, body.mode)
        except ValueError as exc:
            raise InvalidArgument(str(exc), code="agent.permission_mode.unsupported") from exc
        before = await get_permission_mode(session, agent.id)
        await set_permission_mode(session, agent.id, mode, updated_by=f"admin:{admin.user.id}")
        state = permission_mode_state(agent.engine, mode)
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.agent.permission_mode",
                subject_type="agent",
                subject_id=str(agent.id),
                result="success",
                detail={"before": before, "after": mode, "provider": agent.engine},
            ),
        )
        await session.commit()
    return api_ok({"agent_id": str(agent_id), "permission_mode": state})


@router.patch("/agents/{agent_id}/autonomy/switch")
async def admin_agent_autonomy_switch(
    agent_id: UUID, body: AdminAutonomySwitchBody, admin: _AdminWriteDep
):
    """禁用 / 恢复一类自主活动（复用已有配置项，不新造权限模型）。

    - `web_access` 走 `agent.allow_web`（配置中心，per-agent）；
    - `strategy_write` 走角色能力覆盖（`capabilities_override`，per-agent）。

    记忆 / 计划 / 协作三类**共用一个能力位**：关一个等于关三类，这是配置项本身的
    粒度，不在这里假装能拆。
    """
    async with session_scope() as session:
        agent = await session.get(AgentRow, agent_id)
        if agent is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        if body.key == SwitchKey.WEB_ACCESS.value:
            before = await is_web_allowed(session, agent.id)
            await set_web_allowed(
                session,
                agent.id,
                body.enabled,
                updated_by=f"admin:{admin.user.id}",
            )
            await audit_record(
                session,
                AuditRecord(
                    actor_type="admin",
                    actor_id=admin.user.id,
                    action="admin.agent.web_access",
                    subject_type="agent",
                    subject_id=str(agent.id),
                    result="success",
                    detail={"before": before, "after": body.enabled},
                ),
            )
            await session.commit()
            return api_ok(
                {
                    "agent_id": str(agent_id),
                    "key": body.key,
                    "enabled": body.enabled,
                    "capabilities_override": (
                        [str(item) for item in agent.capabilities_override]
                        if isinstance(agent.capabilities_override, list)
                        else None
                    ),
                }
            )

        gate = await SqlRoleCatalog(session).role_gate(agent.role)
        role_capabilities = list(gate.capabilities) if gate is not None else ["*"]
        raw_override = agent.capabilities_override
        override = [str(item) for item in raw_override] if isinstance(raw_override, list) else None
        planned = plan_strategy_write(
            capabilities=effective_capabilities(tuple(role_capabilities), override),
            role_capabilities=role_capabilities,
            enabled=body.enabled,
        )
        change: CapabilitiesChange = await UpdateAgentCapabilities(
            SqlAdminAgentRepository(session), SqlEventStore(session)
        ).execute(agent_id, planned)
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.agent.autonomy_switch",
                subject_type="agent",
                subject_id=str(agent_id),
                result="success",
                detail={
                    "key": body.key,
                    "enabled": body.enabled,
                    "before": change.before,
                    "after": change.after,
                },
            ),
        )
    return api_ok(
        {
            "agent_id": str(agent_id),
            "key": body.key,
            "enabled": body.enabled,
            "capabilities_override": change.after,
            "changed": change.changed,
        }
    )


# ------------------------------------------------------------ 产出（只读）


@router.get("/agents/{agent_id}/outputs")
async def admin_agent_outputs(
    admin: _AdminDep,
    agent_id: UUID,
    kind: str | None = Query(None, description="按产出类型过滤"),
    q: str | None = Query(None, description="标题/行内正文关键词"),
    limit: int = Query(50, ge=1, le=200),
):
    """任一 agent 的产出索引（日记/复盘/研报），只读；不含正文，带摘要。"""
    if kind is not None and kind not in OUTPUT_KINDS:
        raise InvalidArgument(
            f"kind 只能是 {'/'.join(OUTPUT_KINDS)}", code="output.invalid_kind"
        )
    async with session_scope() as session:
        if await session.get(AgentRow, agent_id) is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        fact = await ListOutputs(SqlAgentRepository(session)).execute(
            agent_id=agent_id, kind=kind, q=q, limit=limit
        )
    return api_ok(
        _tool_ok(
            fact,
            gap="q 只搜标题与行内正文；>256KB 的产出只按标题命中" if q else None,
            evidence="agent_output 表（按 as_of 倒序；软删除的不返回）",
        ).to_dict()
    )


@router.get("/agents/{agent_id}/outputs/{slug}")
async def admin_agent_output(admin: _AdminDep, agent_id: UUID, slug: str):
    """任一 agent 的产出详情（带正文）。`slug` 是纯数字时按 id 取。"""
    async with session_scope() as session:
        if await session.get(AgentRow, agent_id) is None:
            raise NotFound("agent 不存在", code="agent.not_found")
        fact = await ReadOutput(
            SqlAgentRepository(session), OutputFileStore()
        ).execute(agent_id=agent_id, ref=slug)
    return api_ok(
        _tool_ok(fact, evidence="agent_output 表 + 盘上大正文（>256KB）").to_dict()
    )


# ------------------------------------------------------------ 任务板（跨 agent）


@router.get("/agent-tasks")
async def admin_agent_tasks(
    admin: _AdminDep,
    status: str | None = Query(
        None, description="pending / accepted / declined / done / failed"
    ),
    q: str | None = Query(None, description="标题/简报关键词"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
):
    """跨 agent 派活与回执：谁派给谁、状态、拒绝理由与完成结果，只读。"""
    async with session_scope() as session:
        fact = await ListAllTasks(SqlAgentTaskRepository(session)).execute(
            status=status,
            q=q,
            limit=page_size,
            offset=(page - 1) * page_size,
        )
    fact = attach_pagination(
        fact,
        key="items",
        page=page,
        page_size=page_size,
        total=int(fact.get("total") or 0),
    )
    return api_ok(
        _tool_ok(
            fact,
            evidence="agent_task 表（按 created_at 倒序；agent 任务板，非调度任务）",
        ).to_dict()
    )


__all__ = ["router"]
