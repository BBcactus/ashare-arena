"""strategy 域 REST：Role（授权对象模板）与 Playbook（打法模板）。

两件事分清楚：
- **读**：登录的管理员或 agent 都能读（选型/展示/agent 自查都用得上）；
- **写**：admin 或归属用户本人。打法与角色都是用户私有资源：`user_id` 由凭证
  解析（请求体里的 `agent_id` 一律不认，见 `docs/security.md` §二）；同一用户名下
  所有 agent 共用一份，`visibility=public` 只放宽可见、不放宽可改；
  预设行是公共基线，只有管理员能改。

权限沿用 identity 现有的两套依赖（`require_agent` / 后台会话），本片不新造权限点。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.identity.api.admin_deps import (
    admin_auth_policy,
    admin_session_auth_kwargs,
    has_admin_csrf,
    require_csrf,
)
from app.identity.api.deps import require_agent, require_user
from app.identity.application.admin_auth import AuthenticateAdminSession
from app.identity.domain.admin import AdminPrincipal
from app.identity.infrastructure.admin_repository import SqlAdminRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import get_session, session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import Forbidden, InvalidArgument, NotFound
from app.shared.kernel.trace import get_trace_id
from app.shared.security.auth_dependency import auth_dependency
from app.strategy.application.journal import (
    GetJournal,
    JournalStats,
    JournalViewer,
    ListJournals,
    RecordJournal,
    ReviewJournal,
)
from app.strategy.application.playbooks import (
    CreatePlaybook,
    DeletePlaybook,
    GetPlaybook,
    ListPlaybooks,
    ListPlaybookVersions,
    SetPlaybookShared,
    UpdatePlaybook,
)
from app.strategy.application.role_templates import (
    InstantiateRoleTemplate,
    list_template_payloads,
    template_payload,
)
from app.strategy.application.roles import (
    CreateRole,
    DeleteRole,
    GetRole,
    ListRoles,
    SetRoleShared,
    UpdateRole,
)
from app.strategy.application.trial_budgets import (
    CreateTrialBudget,
    EvaluateTrialBudget,
    GetTrialBudget,
    ListTrialBudgets,
    PauseTrialBudget,
    ResumeTrialBudget,
    RetireTrialBudget,
    UpdateTrialBudget,
)
from app.strategy.infrastructure.journal_facts import SqlJournalFacts
from app.strategy.infrastructure.journal_repository import SqlJournalRepository
from app.strategy.infrastructure.mandate_defaults import SqlMandateDefaults
from app.strategy.infrastructure.repository import SqlPlaybookRepository, SqlRoleRepository
from app.strategy.infrastructure.role_references import SqlRoleReferenceRepository
from app.strategy.infrastructure.trial_budget_facts import SqlTrialBudgetFacts
from app.strategy.infrastructure.trial_budget_repository import SqlTrialBudgetRepository
from app.strategy.infrastructure.trial_replay_adapter import IntradayReplayRunner

router = APIRouter(prefix="/api/v1/strategy", tags=["strategy"])

_SessionDep = Annotated[AsyncSession, Depends(get_session)]
_KeyPath = Annotated[str, Path(min_length=2, max_length=64, description="playbook key，如 daban")]
_NamePath = Annotated[
    str, Path(min_length=1, max_length=64, description="role name，如 稳健打板手")
]
_StatusQuery = Annotated[str | None, Query(description="active / draft")]
_SourceQuery = Annotated[str | None, Query(description="preset / user / agent")]
_JournalAgentQuery = Annotated[
    UUID | None, Query(description="按 agent 过滤；agent 凭证只能是自己")
]
_JournalDecisionQuery = Annotated[str | None, Query(description="buy / sell / hold / watch")]
_JournalCodeQuery = Annotated[str | None, Query(description="标的代码过滤")]
_JournalPlaybookQuery = Annotated[str | None, Query(description="打法 key 过滤")]
_JournalSetupQuery = Annotated[str | None, Query(description="setup 过滤")]
_JournalLimitQuery = Annotated[int, Query(ge=1, le=200)]
_JournalOffsetQuery = Annotated[int, Query(ge=0)]
_JournalByQuery = Annotated[
    str,
    Query(description="setup / playbook / playbook_version / market_stage / sector / code"),
]
_JournalMinSampleQuery = Annotated[
    int,
    Query(ge=1, le=100, description="样本门槛：低于此数标 insufficient/preliminary"),
]
_JournalIdPath = Annotated[int, Path(ge=1, description="交易日志 id")]


# ------------------------------------------------------------------ 调用者


@dataclass(frozen=True, slots=True)
class Actor:
    """一次 strategy 写请求的调用者（admin / agent / 登录用户）。

    `user_id` 是角色归属与权限判定的口径：角色是用户私有资源，同一用户名下
    所有 agent 都能选用；admin 没有用户归属，但拥有管理员权限。
    """

    actor_type: str  # admin / agent / owner
    actor_id: str
    agent_id: UUID | None = None
    user_id: UUID | None = None
    is_admin: bool = False


async def _admin_principal(request: Request) -> AdminPrincipal | None:
    """有后台 Cookie 才走后台会话；没有就返回 None，交给 agent 凭证。

    后台 Cookie 的 Path 放宽到 `/api/v1` 后，同一浏览器里的用户端页面也会带上它。
    写方法没带 `X-Admin-Request: 1` 时不认后台会话（与管理后台 OpenAPI 的
    `AdminSession AND AdminRequestHeader` 一致），回退到用户 JWT / agent 凭证，
    否则用户页的写请求会被 `require_csrf` 403。
    """
    if not has_admin_csrf(request):
        return None
    token = request.cookies.get(settings.admin_cookie_name)
    if not token:
        return None
    async with session_scope() as session:
        return await AuthenticateAdminSession(SqlAdminRepository(session)).execute(
            token,
            policy=admin_auth_policy(),
            **admin_session_auth_kwargs(),
        )


@auth_dependency
async def current_actor(request: Request) -> Actor:
    """先认后台会话（带 CSRF 闸），再退 agent 凭证（apikey / 用户 JWT）。"""
    principal = await _admin_principal(request)
    if principal is not None:
        require_csrf(request)
        return Actor(
            actor_type="admin",
            actor_id=f"admin:{principal.user.username}",
            is_admin=True,
        )
    identity = None
    try:
        identity = await require_agent(request)
    except NotFound as exc:
        # 登录了但没选 agent：写接口也必须能建角色/打法，否则用户一进页面就 404。
        # 这里的 user 是 JWT 用户，权限按用户归属判定；agent 凭证仍优先。
        if exc.code != "agent.none":
            raise
    except Forbidden as exc:
        # 用户 JWT 选中了停用/软删的 agent：`require_agent` 按「停用即全停」拒 403。
        # 但策略目录/角色/打法归属**用户**，不依赖 agent 能工作——回退成 user actor，
        # 让 `/strategy/playbooks` 这类路由保持原状态码（PR #344 复评 P2）。apikey
        # 通道的停用仍走 401（`Authenticate`），不会落到这里。
        if exc.code not in ("agent.disabled", "agent.deleted"):
            raise
    if identity is not None:
        return Actor(
            actor_type="agent",
            actor_id=str(identity.agent.id),
            agent_id=identity.agent.id,
            user_id=identity.user_id or identity.agent.owner_user_id,
        )
    user = await require_user(request)
    return Actor(
        actor_type="owner",
        actor_id=f"user:{user.user.username}",
        user_id=user.user.id,
    )


_ActorDep = Annotated[Actor, Depends(current_actor)]


@auth_dependency
async def current_viewer(request: Request) -> Actor:
    """GET 专用：与 `current_actor` 同一口径，保留独立依赖名方便审计/扩展。

    早期实现只允许「已登录但无 agent」的用户读目录；现在 `current_actor` 本身
    就会在 `agent.none` 时退回用户身份，所以这里直接复用。
    """
    return await current_actor(request)


_ViewerDep = Annotated[Actor, Depends(current_viewer)]


# ------------------------------------------------------------------ 请求体


class PlaybookCreateBody(BaseModel):
    key: str = Field(..., min_length=2, max_length=64, description="机器 key，如 daban / custom_x")
    name: str = Field(..., min_length=1, max_length=64, description="中文名，如 打板")
    template: dict[str, Any] = Field(
        ..., description="声明式模板，至少含 mode/sizing_pct/stop_loss_pct"
    )
    description: str | None = Field(None, max_length=2000)
    source: str | None = Field(
        None, description="preset / user / agent（agent 凭证调用时强制 agent）"
    )
    agent_id: UUID | None = Field(None, description="仅管理员可指定；agent 调用时忽略")
    visibility: str | None = Field(None, description="private / public，默认 private")
    status: str | None = Field(None, description="active / draft，默认 active")


class PlaybookUpdateBody(BaseModel):
    template: dict[str, Any] | None = None
    description: str | None = Field(None, max_length=2000)
    name: str | None = Field(None, min_length=1, max_length=64)
    status: str | None = Field(None, description="active / draft")
    visibility: str | None = Field(None, description="private / public")
    change_reason: str | None = Field(
        None, max_length=1000, description="为什么改这一版（写入版本历史，旧版保留可追溯）"
    )


class RoleCreateBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    mandate: dict[str, Any] | None = Field(
        None,
        description=(
            "不传 / 只传部分字段 → 用配置中心 risk.default.*（初始配额）补齐；"
            "传了的值照常校验，越界 422"
        ),
    )
    allowed_playbooks: list[str] | None = None
    forbidden: list[str] | None = None
    style: str | None = Field(None, max_length=200)
    horizon: str | None = Field(None, max_length=32)
    brief: dict[str, Any] | None = Field(
        None, description="5 区块长文本说明：persona/buy_logic/sell_logic/risk_discipline/notes"
    )
    tags: list[str] | None = Field(
        None, description="展示用分类标签，如 [游资, 打板, 短线]；空=无标签"
    )
    preset_subscriptions: list[str] | None = Field(
        None,
        description=(
            "绑定此角色时带出的预设事件订阅（事件类型或 `域.*` 通配）；"
            "只是默认值，绑定后用户/agent 可随意增删。空=不带出"
        ),
    )
    kind: str | None = Field(
        None, description="trading / research / risk / review；缺省 trading（交易角色）"
    )
    capabilities: list[str] | None = Field(
        None,
        description=(
            "能力清单：market.read / account.read / trading.write / strategy.read / "
            "strategy.write，`*`=全量；缺省按 kind 填（trading=[*]，其余只读+写作）"
        ),
    )
    trading_enabled: bool | None = Field(
        None, description="是否允许开仓；非 trading 类角色不允许为 true"
    )
    budget: dict[str, Any] | None = Field(
        None, description="日预算：max_tokens_per_day / max_runs_per_day / max_cost_per_day_cny"
    )
    run_profile: dict[str, Any] | None = Field(
        None,
        description=(
            "怎么跑：run_timeout_seconds / max_wakes_per_day / max_run_tokens / "
            "checkpoint_required / resume_limit / model"
        ),
    )
    output_contract: dict[str, Any] | None = Field(
        None, description="交付契约：deliverable / format / sections / requires_evidence"
    )
    seed_files: dict[str, str] | None = Field(
        None,
        description=(
            "角色首次绑定 agent 时写入工作区的初始文件（路径 → 正文），只补缺失文件、"
            "不覆盖已有文件；路径如 SOUL.md / ROLE.md / AGENTS.md / memory/notes.md"
        ),
    )
    seed_version: int | None = Field(None, ge=1, description="种子版本，缺省 1")
    mentor_benchmark: dict[str, Any] | None = Field(
        None, description="导师/席位基准元数据（外部参照，仅统计参考）"
    )
    evaluation_contract: dict[str, Any] | None = Field(
        None,
        description=(
            "评估契约：mode（apprentice/self_created/hybrid）/ min_sample / window / "
            "primary_metric / style_similarity_enabled"
        ),
    )
    template_key: str | None = Field(
        None, max_length=64, description="启动包模板 key：apprentice / self_created / hybrid"
    )
    source: str | None = Field(None, description="preset / user / agent（agent 调用时强制 agent）")
    agent_id: UUID | None = Field(None, description="仅管理员可指定；agent 调用时忽略")
    visibility: str | None = Field(None, description="private / public，默认 private")
    status: str | None = Field(None, description="active / draft")


class RoleUpdateBody(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=64, description="改名，缺省不改")
    mandate: dict[str, Any] | None = None
    allowed_playbooks: list[str] | None = None
    forbidden: list[str] | None = None
    style: str | None = Field(None, max_length=200)
    horizon: str | None = Field(None, max_length=32)
    brief: dict[str, Any] | None = Field(
        None, description="整段替换；传 null/{} 清空。不传则保留原值"
    )
    tags: list[str] | None = Field(None, description="整组替换；传 [] 清空。不传则保留原值")
    preset_subscriptions: list[str] | None = Field(
        None, description="整组替换；传 [] 清空（不再带出预设）。不传则保留原值"
    )
    kind: str | None = Field(
        None,
        description="改类型：trading / research / risk / review。换类型时未显式传的档案字段重置为新类型默认值",
    )
    capabilities: list[str] | None = Field(None, description="整组替换；`*`=全量")
    trading_enabled: bool | None = Field(
        None, description="只有 trading 类角色能为 true；换 kind 时缺省按新类型重置"
    )
    budget: dict[str, Any] | None = Field(None, description="整包替换")
    run_profile: dict[str, Any] | None = Field(None, description="整包替换")
    output_contract: dict[str, Any] | None = Field(None, description="整包替换")
    seed_files: dict[str, str] | None = Field(
        None, description="整包替换；传 {} 清空。只影响之后首次绑定的 agent，不改已有文件"
    )
    seed_version: int | None = Field(None, ge=1)
    mentor_benchmark: dict[str, Any] | None = Field(None, description="整包替换")
    evaluation_contract: dict[str, Any] | None = Field(None, description="整包替换")
    template_key: str | None = Field(
        None, max_length=64, description="启动包模板 key；传 null 清空，不传保留原值"
    )
    visibility: str | None = Field(None, description="private / public")
    status: str | None = Field(None, description="active / draft")


class RoleTemplateInstantiateBody(BaseModel):
    """按启动包模板创建角色：未显式传的字段用模板默认值。"""

    name: str | None = Field(
        None, min_length=1, max_length=64, description="角色名；缺省为模板名"
    )
    role_card: dict[str, Any] | None = Field(
        None,
        description=(
            "角色卡字段覆盖（写入 ROLE.md）：mode / declared_style / focus / "
            "verification / main_hypothesis"
        ),
    )
    mandate: dict[str, Any] | None = None
    allowed_playbooks: list[str] | None = None
    forbidden: list[str] | None = None
    style: str | None = Field(None, max_length=200)
    horizon: str | None = Field(None, max_length=32)
    brief: dict[str, Any] | None = None
    tags: list[str] | None = None
    preset_subscriptions: list[str] | None = None
    kind: str | None = None
    capabilities: list[str] | None = None
    trading_enabled: bool | None = None
    budget: dict[str, Any] | None = None
    run_profile: dict[str, Any] | None = None
    output_contract: dict[str, Any] | None = None
    seed_files: dict[str, str] | None = None
    seed_version: int | None = Field(None, ge=1)
    mentor_benchmark: dict[str, Any] | None = None
    evaluation_contract: dict[str, Any] | None = None
    source: str | None = Field(None, description="仅管理员可指定；否则按调用者类型推导")
    agent_id: UUID | None = Field(None, description="仅管理员可指定")
    visibility: str | None = Field(None, description="private / public，默认 private")
    status: str | None = Field(None, description="active / draft，默认 active")


class ShareBody(BaseModel):
    """旧分享开关：等价于切换 visibility（public ⇔ shared=True）；预设角色 422。"""

    shared: bool


def _provided(body: BaseModel, field: str) -> bool:
    """Pydantic v2：只有显式出现在请求体里的字段才算「要改」（区别于缺省）。"""
    return field in body.model_fields_set


#: agent 凭证不能自己写的权限档案：决定「能看见什么工具、能不能开仓」。
#: owner（登录用户）与管理员不受限——这是「谁能给我发权限」的分界。
_AGENT_FORBIDDEN_PROFILE_FIELDS = ("capabilities", "kind", "trading_enabled")


def _reject_agent_profile_fields(actor: Actor, body: BaseModel) -> None:
    """agent actor 禁止改角色的 capabilities / kind / trading_enabled（D1 安全加固）。

    这三项是提权路径：`capabilities` 决定工具可见面，`trading_enabled` 决定能否开仓，
    `kind` 会把前两者重置成新类型默认值。即使角色当前没绑到调用者身上，agent 也不能
    通过写同用户其它角色绕开（`_owns` 允许它改同名下的角色）。默认值（不显式传）不受
    影响；owner 在控制台、管理员走后台仍可正常设置。
    """
    if actor.agent_id is None:
        return
    provided = [field for field in _AGENT_FORBIDDEN_PROFILE_FIELDS if _provided(body, field)]
    if provided:
        raise Forbidden(
            "agent 不能修改角色的 capabilities / kind / trading_enabled，请 owner 在控制台调整",
            code="strategy.role.agent_profile_forbidden",
            detail={"fields": provided},
        )


# ------------------------------------------------------------------ 审计


async def _audit(
    session: AsyncSession,
    actor: Actor,
    *,
    action: str,
    subject_type: str,
    subject_id: str,
    detail: dict[str, Any],
    result: str = "success",
) -> None:
    """写操作落 append-only 审计（`backend/CLAUDE.md` §10）。"""
    await audit_record(
        session,
        AuditRecord(
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
            action=action,
            subject_type=subject_type,
            subject_id=subject_id,
            trace_id=get_trace_id(),
            result=result,
            detail=detail,
        ),
    )


# ------------------------------------------------------------------ Playbook


@router.get("/playbooks")
async def list_playbooks(
    session: _SessionDep,
    actor: _ViewerDep,
    status: _StatusQuery = None,
    source: _SourceQuery = None,
):
    """打法列表（不含 template，详情走 `/playbooks/{key}`）。"""
    result = await ListPlaybooks(SqlPlaybookRepository(session)).execute(
        status=status,
        source=source,
        viewer_user_id=actor.user_id,
        viewer_is_admin=actor.is_admin,
    )
    return api_ok(result.to_dict())


@router.get("/playbooks/{key}")
async def get_playbook(session: _SessionDep, actor: _ViewerDep, key: _KeyPath):
    """单个打法详情：template 全量（agent 据此执行，不用猜参数）。他人的私有打法 404。"""
    result = await GetPlaybook(SqlPlaybookRepository(session)).execute(
        key, viewer_user_id=actor.user_id, viewer_is_admin=actor.is_admin
    )
    return api_ok(result.to_dict())


@router.get("/playbooks/{key}/versions")
async def list_playbook_versions(session: _SessionDep, actor: _ViewerDep, key: _KeyPath):
    """打法版本历史（按 version 倒序）：每版含当时的模板/说明/变更原因/生效时间，旧版不被覆盖。"""
    result = await ListPlaybookVersions(SqlPlaybookRepository(session)).execute(
        key, viewer_user_id=actor.user_id, viewer_is_admin=actor.is_admin
    )
    return api_ok(result.to_dict())


@router.post("/playbooks")
async def create_playbook(
    session: _SessionDep,
    actor: _ActorDep,
    body: PlaybookCreateBody,
):
    """新建打法：归属当前用户（同一用户名下 agent 都可选用），默认私有。

    - admin 可以指定 source/agent_id；归属用户为空（公共基线）；
    - agent 凭证固定 source=agent、agent_id 取自 apikey，归属用户取其 owner；
    - 用户 JWT：**不需要先建 agent**，落 source=user + 当前 user_id。入库默认
      private，公开走 `PUT /playbooks/{key}/share` 或建/改时传 visibility。
    """
    if actor.is_admin and body.source:
        source = body.source
        agent_id = body.agent_id
    elif actor.agent_id is not None:
        source = "agent"
        agent_id = actor.agent_id
    else:
        source = "user"
        agent_id = None
    visibility = body.visibility or "private"
    result = await CreatePlaybook(SqlPlaybookRepository(session)).execute(
        key=body.key,
        name=body.name,
        template=body.template,
        description=body.description,
        source=source,
        agent_id=agent_id,
        user_id=actor.user_id,
        visibility=visibility,
        status=body.status or "active",
    )
    playbook = (result.fact or {}).get("playbook") or {}
    await _audit(
        session,
        actor,
        action="strategy.playbook.create",
        subject_type="playbook",
        subject_id=str(playbook.get("key", body.key)),
        detail={"source": source, "visibility": visibility, "version": playbook.get("version")},
    )
    await session.commit()
    return api_ok(result.to_dict())


@router.put("/playbooks/{key}")
async def update_playbook(
    session: _SessionDep,
    actor: _ActorDep,
    body: PlaybookUpdateBody,
    key: _KeyPath,
):
    """更新打法模板/说明/状态，version 自增（模板演进可追溯）。"""
    result = await UpdatePlaybook(SqlPlaybookRepository(session)).execute(
        key,
        template=body.template,
        description=body.description,
        name=body.name,
        status=body.status,
        visibility=body.visibility,
        change_reason=body.change_reason,
        created_by=actor.actor_id,
        actor_is_admin=actor.is_admin,
        actor_user_id=actor.user_id,
        actor_agent_id=actor.agent_id,
    )
    playbook = (result.fact or {}).get("playbook") or {}
    await _audit(
        session,
        actor,
        action="strategy.playbook.update",
        subject_type="playbook",
        subject_id=key,
        detail={"version": playbook.get("version"), "fields": _changed(body)},
    )
    await session.commit()
    return api_ok(result.to_dict())


@router.delete("/playbooks/{key}")
async def delete_playbook(session: _SessionDep, actor: _ActorDep, key: _KeyPath):
    """删除打法：预设不可删（409 `playbook.preset_protected`）；其余仅生成者本人或管理员。"""
    result = await DeletePlaybook(SqlPlaybookRepository(session)).execute(
        key,
        actor_is_admin=actor.is_admin,
        actor_user_id=actor.user_id,
    )
    await _audit(
        session,
        actor,
        action="strategy.playbook.delete",
        subject_type="playbook",
        subject_id=key,
        detail={},
    )
    await session.commit()
    return api_ok(result.to_dict())


@router.put("/playbooks/{key}/share")
async def share_playbook(
    session: _SessionDep,
    actor: _ActorDep,
    body: ShareBody,
    key: _KeyPath,
):
    """分享/撤回自己的打法。分享后别人能看到并选用，但仍只有作者能改。

    幂等：目标值与现状一致时返回 `changed=false`，不重复写审计动作之外的状态。
    """
    result = await SetPlaybookShared(SqlPlaybookRepository(session)).execute(
        key,
        shared=body.shared,
        actor_user_id=actor.user_id,
        actor_is_admin=actor.is_admin,
    )
    await _audit(
        session,
        actor,
        action="strategy.playbook.share",
        subject_type="playbook",
        subject_id=key,
        detail={"shared": body.shared, "changed": bool((result.fact or {}).get("changed"))},
    )
    await session.commit()
    return api_ok(result.to_dict())


# ------------------------------------------------------------------ Trade Journal


def _journal_viewer(actor: Actor) -> JournalViewer:
    """把 Actor 翻成日志权限视角：管理员 / agent（只能看写自己）/ 登录用户（自己的 agent）。"""
    if actor.is_admin:
        return JournalViewer(kind="admin", label=actor.actor_id)
    if actor.agent_id is not None:
        return JournalViewer(
            kind="agent",
            agent_id=actor.agent_id,
            user_id=actor.user_id,
            label=f"agent:{actor.agent_id}",
        )
    return JournalViewer(kind="owner", user_id=actor.user_id, label=f"user:{actor.user_id}")


class JournalCreateBody(BaseModel):
    agent_id: UUID | None = Field(
        None,
        description="owner/admin 记录时必填（目标 agent）；agent 凭证可省略（= 自己）",
    )
    decision: str = Field(..., description="buy / sell / hold / watch")
    reason: str = Field(..., description="当时理由（必填）")
    code: str | None = Field(None, description="标的代码，如 600519；buy/sell 必填")
    name: str | None = Field(None, max_length=64)
    sector: str | None = Field(None, max_length=64)
    playbook_key: str | None = Field(None, min_length=2, max_length=64)
    playbook_version: int | None = Field(
        None, description="打法版本；缺省 = 当前版本；历史版本也可引用（旧版可追溯）"
    )
    setup: str | None = Field(None, max_length=64, description="打法内具体 setup，如 首板回封")
    hypothesis: str | None = Field(None, max_length=2000)
    invalidation: str | None = Field(None, max_length=2000)
    plan_position_pct: float | None = Field(None, description="计划仓位百分比 0..100")
    risk_points: str | None = Field(None, max_length=2000)
    market_snapshot: dict[str, Any] | None = Field(
        None, description="当时市场特征快照；缺省/空 记显式 unknown，不编造"
    )
    decision_at: datetime | None = Field(
        None, description="决策时间（ISO8601，带时区）；缺省 = 现在"
    )
    order_id: int | None = Field(
        None, description="可选：显式关联订单 id（否则按 agent+标的+方向自动找）"
    )
    account_id: UUID | None = Field(None, description="可选：账户 id；缺省用 agent 默认绑定账户")


class JournalReviewBody(BaseModel):
    verdict: str = Field(..., description="right / wrong / mixed / unknown")
    error_type: str | None = Field(
        None,
        description=(
            "entry_timing / exit_timing / position_size / risk_control / "
            "thesis_error / missed_opportunity / execution / other"
        ),
    )
    lessons: str | None = None
    tags: list[str] | None = None
    notes: str | None = None
    horizon_days: int = Field(5, description="反事实观察窗口（交易日数，1..60）")


@router.post("/journal")
async def record_journal(session: _SessionDep, actor: _ActorDep, body: JournalCreateBody):
    """记录一条交易日志/决策（当时视角）：理由/假设/失效条件/打法版本/市场快照。

    成交价、数量、费用、已实现/浮动盈亏由服务端从订单/成交流水回读（`actual`），
    agent 不能手填覆盖；对不上就显式 `unknown`。不阻塞下单、不强制每笔记录。
    """
    result = await RecordJournal(
        SqlJournalRepository(session),
        SqlJournalFacts(session),
        SqlPlaybookRepository(session),
    ).execute(
        _journal_viewer(actor),
        decision=body.decision,
        reason=body.reason,
        agent_id=body.agent_id,
        code=body.code,
        name=body.name,
        sector=body.sector,
        playbook_key=body.playbook_key,
        playbook_version=body.playbook_version,
        setup=body.setup,
        hypothesis=body.hypothesis,
        invalidation=body.invalidation,
        plan_position_pct=body.plan_position_pct,
        risk_points=body.risk_points,
        market_snapshot=body.market_snapshot,
        decision_at=body.decision_at,
        order_id=body.order_id,
        account_id=body.account_id,
    )
    entry = (result.fact or {}).get("journal") or {}
    await _audit(
        session,
        actor,
        action="strategy.journal.create",
        subject_type="trade_journal",
        subject_id=str(entry.get("id")),
        detail={
            "agent_id": entry.get("agent_id"),
            "decision": entry.get("decision"),
            "code": entry.get("code"),
            "playbook_key": entry.get("playbook_key"),
            "playbook_version": entry.get("playbook_version"),
            "order_id": entry.get("order_id"),
        },
    )
    await session.commit()
    return api_ok(result.to_dict())


@router.get("/journal")
async def list_journals(
    session: _SessionDep,
    actor: _ViewerDep,
    agent_id: _JournalAgentQuery = None,
    decision: _JournalDecisionQuery = None,
    code: _JournalCodeQuery = None,
    playbook_key: _JournalPlaybookQuery = None,
    setup: _JournalSetupQuery = None,
    limit: _JournalLimitQuery = 50,
    offset: _JournalOffsetQuery = 0,
):
    """交易日志列表（归属范围：agent 自己 / owner 自己的 agent 与记录 / admin 全部）。"""
    result = await ListJournals(SqlJournalRepository(session), SqlJournalFacts(session)).execute(
        _journal_viewer(actor),
        agent_id=agent_id,
        decision=decision,
        code=code,
        playbook_key=playbook_key,
        setup=setup,
        limit=limit,
        offset=offset,
    )
    return api_ok(result.to_dict())


@router.get("/journal/stats")
async def journal_stats(
    session: _SessionDep,
    actor: _ViewerDep,
    by: _JournalByQuery = "setup",
    min_sample: _JournalMinSampleQuery = 5,
    agent_id: _JournalAgentQuery = None,
    code: _JournalCodeQuery = None,
    playbook_key: _JournalPlaybookQuery = None,
):
    """统计归因：按维度汇总胜率/盈亏比/期望/费用滑点/回撤/空仓机会成本；样本不足显式提示。"""
    result = await JournalStats(SqlJournalRepository(session), SqlJournalFacts(session)).execute(
        _journal_viewer(actor),
        by=by,
        min_sample=min_sample,
        agent_id=agent_id,
        code=code,
        playbook_key=playbook_key,
    )
    return api_ok(result.to_dict())


@router.get("/journal/{journal_id}")
async def get_journal(
    session: _SessionDep,
    actor: _ViewerDep,
    journal_id: _JournalIdPath,
):
    """单条日志详情：当时记录 + 实际事实（actual）+ 事后复盘（review，含 post_hoc 反事实）。"""
    result = await GetJournal(SqlJournalRepository(session), SqlJournalFacts(session)).execute(
        journal_id, _journal_viewer(actor)
    )
    return api_ok(result.to_dict())


@router.post("/journal/{journal_id}/review")
async def review_journal(
    session: _SessionDep,
    actor: _ActorDep,
    body: JournalReviewBody,
    journal_id: _JournalIdPath,
):
    """事后复盘：结论/错误类型/教训标签 + 用决策日之后日线算反事实（事前事后分开标注）。"""
    result = await ReviewJournal(SqlJournalRepository(session), SqlJournalFacts(session)).execute(
        journal_id,
        _journal_viewer(actor),
        verdict=body.verdict,
        error_type=body.error_type,
        lessons=body.lessons,
        tags=body.tags,
        notes=body.notes,
        horizon_days=body.horizon_days,
    )
    review = (result.fact or {}).get("review") or {}
    counterfactual = review.get("counterfactual") or {}
    await _audit(
        session,
        actor,
        action="strategy.journal.review",
        subject_type="trade_journal",
        subject_id=str(journal_id),
        detail={
            "verdict": review.get("verdict"),
            "error_type": review.get("error_type"),
            "counterfactual_status": counterfactual.get("status"),
            "horizon_days": review.get("horizon_days"),
        },
    )
    await session.commit()
    return api_ok(result.to_dict())


# ------------------------------------------------------------------ Role


@router.get("/roles")
async def list_roles(
    session: _SessionDep,
    actor: _ViewerDep,
    status: _StatusQuery = None,
    source: _SourceQuery = None,
):
    """角色列表：本人创建的全部 + 预设 + 其他用户公开的角色；管理员看全部。"""
    result = await ListRoles(SqlRoleRepository(session)).execute(
        status=status,
        source=source,
        viewer_user_id=actor.user_id,
        viewer_is_admin=actor.is_admin,
    )
    return api_ok(result.to_dict())


@router.get("/role-templates")
async def list_role_templates(_actor: _ViewerDep):
    """列出角色启动包模板（apprentice / self_created / hybrid）。"""
    items = list_template_payloads()
    return api_ok({"items": items, "count": len(items)})


@router.get("/role-templates/{key}")
async def get_role_template(_actor: _ViewerDep, key: _NamePath):
    """读取单个启动包模板（含 seed_files / mentor_benchmark / evaluation_contract）。"""
    return api_ok(template_payload(key))


@router.post("/role-templates/{key}/instantiate")
async def instantiate_role_template(
    session: _SessionDep,
    actor: _ActorDep,
    body: RoleTemplateInstantiateBody,
    key: _NamePath,
):
    """用启动包模板创建角色：烘焙模板 seed_files 并记录 template_key。"""
    _reject_agent_profile_fields(actor, body)
    data = body.model_dump(exclude_unset=True)
    name = data.pop("name", None)
    role_card = data.pop("role_card", None)
    source = data.pop("source", None)
    role_agent_id = (
        data.pop("agent_id", None) if actor.is_admin else actor.agent_id
    )
    if not actor.is_admin:
        source = "agent" if actor.agent_id else "user"
    elif not source:
        source = "user"
    if source == "agent" and role_agent_id is None:
        raise InvalidArgument(
            "source=agent 时无法解析到调用者的 agent_id",
            code="strategy.role.agent_required",
        )
    role_visibility = data.pop("visibility", None) or "private"
    role_status = data.pop("status", None) or "active"
    result = await InstantiateRoleTemplate(
        SqlRoleRepository(session), SqlMandateDefaults(session)
    ).execute(
        key,
        name=name,
        overrides={
            **data,
            "source": source,
            "agent_id": role_agent_id,
            "visibility": role_visibility,
            "status": role_status,
        },
        role_card=role_card,
        actor_is_admin=actor.is_admin,
        actor_user_id=actor.user_id,
        actor_agent_id=actor.agent_id,
    )
    created = (result.fact or {}).get("role") or {}
    await _audit(
        session,
        actor,
        action="strategy.role_template.instantiate",
        subject_type="role_template",
        subject_id=key,
        detail={
            "role": created.get("name"),
            "template_key": created.get("template_key"),
            "source": created.get("source"),
            "visibility": created.get("visibility"),
            "seed_files": sorted(created.get("seed_files") or {}),
        },
    )
    await session.commit()
    return api_ok(result.to_dict())


@router.get("/roles/{name}")
async def get_role(session: _SessionDep, actor: _ViewerDep, name: _NamePath):
    """单个角色详情。他人的私有角色 404（不泄露是否存在）。"""
    result = await GetRole(SqlRoleRepository(session)).execute(
        name, viewer_user_id=actor.user_id, viewer_is_admin=actor.is_admin
    )
    return api_ok(result.to_dict())


@router.post("/roles")
async def create_role(
    session: _SessionDep,
    actor: _ActorDep,
    body: RoleCreateBody,
):
    """新建自定义角色：归属当前用户（同一用户名下 agent 都可选用），默认私有。

    预设只由迁移/管理员建；agent 不能在参数里传别人的 agent_id 冒充归属。
    `mandate` 可整体省略——用配置中心的「初始配额」（`risk.default.*`），只给部分
    字段时缺的用默认补齐；更新角色（PATCH/PUT）不套默认。
    """
    _reject_agent_profile_fields(actor, body)
    source = (
        body.source if actor.is_admin and body.source else ("agent" if actor.agent_id else "user")
    )
    role_agent_id = body.agent_id if actor.is_admin else actor.agent_id
    if source == "agent" and role_agent_id is None:
        raise InvalidArgument(
            "source=agent 时无法解析到调用者的 agent_id",
            code="strategy.role.agent_required",
        )
    result = await CreateRole(SqlRoleRepository(session), SqlMandateDefaults(session)).execute(
        name=body.name,
        mandate=body.mandate,
        allowed_playbooks=body.allowed_playbooks,
        forbidden=body.forbidden,
        style=body.style,
        horizon=body.horizon,
        brief=body.brief,
        tags=body.tags,
        preset_subscriptions=body.preset_subscriptions,
        kind=body.kind,
        capabilities=body.capabilities,
        trading_enabled=body.trading_enabled,
        budget=body.budget,
        run_profile=body.run_profile,
        output_contract=body.output_contract,
        seed_files=body.seed_files,
        seed_version=body.seed_version,
        mentor_benchmark=body.mentor_benchmark,
        evaluation_contract=body.evaluation_contract,
        template_key=body.template_key,
        source=source,
        agent_id=role_agent_id,
        user_id=actor.user_id,
        visibility=body.visibility or "private",
        status=body.status or "active",
    )
    await _audit(
        session,
        actor,
        action="strategy.role.create",
        subject_type="role",
        subject_id=body.name,
        detail={
            "source": source,
            "visibility": body.visibility or "private",
            "allowed_playbooks": body.allowed_playbooks or [],
            "kind": body.kind,
            "trading_enabled": body.trading_enabled,
            "seed_files": sorted(body.seed_files or {}),
            "seed_version": body.seed_version,
            "template_key": body.template_key,
        },
    )
    await session.commit()
    return api_ok(result.to_dict())


@router.put("/roles/{name}")
async def update_role(
    session: _SessionDep,
    actor: _ActorDep,
    body: RoleUpdateBody,
    name: _NamePath,
):
    """更新角色；只有创建者本人或管理员能改（他人的公开角色只读）。"""
    _reject_agent_profile_fields(actor, body)
    result = await UpdateRole(
        SqlRoleRepository(session), SqlRoleReferenceRepository(session)
    ).execute(
        name,
        mandate=body.mandate,
        allowed_playbooks=body.allowed_playbooks,
        forbidden=body.forbidden,
        style=body.style,
        horizon=body.horizon,
        **({"brief": body.brief} if _provided(body, "brief") else {}),
        tags=body.tags,
        preset_subscriptions=body.preset_subscriptions,
        kind=body.kind,
        capabilities=body.capabilities,
        trading_enabled=(body.trading_enabled if _provided(body, "trading_enabled") else None),
        budget=body.budget,
        run_profile=body.run_profile,
        output_contract=body.output_contract,
        seed_files=body.seed_files,
        seed_version=body.seed_version,
        mentor_benchmark=body.mentor_benchmark,
        evaluation_contract=body.evaluation_contract,
        **({"template_key": body.template_key} if _provided(body, "template_key") else {}),
        visibility=body.visibility,
        status=body.status,
        new_name=body.name,
        actor_is_admin=actor.is_admin,
        actor_user_id=actor.user_id,
        actor_agent_id=actor.agent_id,
    )
    await _audit(
        session,
        actor,
        action="strategy.role.update",
        subject_type="role",
        subject_id=name,
        detail={"fields": _changed(body)},
    )
    await session.commit()
    return api_ok(result.to_dict())


@router.delete("/roles/{name}")
async def delete_role(session: _SessionDep, actor: _ActorDep, name: _NamePath):
    """删除角色：只允许删自己创建的（管理员可删任意）；预设/他人角色 404/403。"""
    result = await DeleteRole(
        SqlRoleRepository(session), SqlRoleReferenceRepository(session)
    ).execute(name, actor_user_id=actor.user_id, actor_is_admin=actor.is_admin)
    await _audit(
        session,
        actor,
        action="strategy.role.delete",
        subject_type="role",
        subject_id=name,
        detail={},
    )
    await session.commit()
    return api_ok(result.to_dict())


@router.put("/roles/{name}/share")
async def share_role(
    session: _SessionDep,
    actor: _ActorDep,
    body: ShareBody,
    name: _NamePath,
):
    """旧分享接口：等价于把角色切到 public / private（只有创建者能改）。"""
    result = await SetRoleShared(SqlRoleRepository(session)).execute(
        name,
        shared=body.shared,
        actor_user_id=actor.user_id,
        actor_is_admin=actor.is_admin,
    )
    await _audit(
        session,
        actor,
        action="strategy.role.share",
        subject_type="role",
        subject_id=name,
        detail={"shared": body.shared, "changed": bool((result.fact or {}).get("changed"))},
    )
    await session.commit()
    return api_ok(result.to_dict())


def _changed(body: BaseModel) -> list[str]:
    return [name for name, value in body.model_dump().items() if value is not None]


# ------------------------------------------------------------------ AI 草稿


class AiDraftBody(BaseModel):
    prompt: str = Field(..., min_length=2, max_length=2000, description="一句话描述想要的风格/打法")


async def _ai_result(coro):
    """把 LLM 通道错误翻成项目统一错误码（前端按 code 给不同提示）。"""
    from app.shared.kernel.errors import DataUnavailable
    from app.shared.llm import LlmInvalidOutput, LlmTimeout, LlmUnavailable

    try:
        return await coro
    except LlmTimeout as exc:
        raise DataUnavailable(str(exc), code="strategy.ai.timeout") from exc
    except LlmUnavailable as exc:
        raise DataUnavailable(str(exc), code="strategy.ai.unavailable") from exc
    except LlmInvalidOutput as exc:
        raise InvalidArgument(f"模型输出不合法：{exc}", code="strategy.ai.invalid_output") from exc


@router.post("/roles/ai-draft")
async def ai_role_draft(session: _SessionDep, actor: _ActorDep, body: AiDraftBody):
    """根据一句话生成角色草稿；只返回字段，不落库（用户确认后再走 POST /roles）。

    生成时把「当前可用打法 key」喂给模型，避免它编不存在的打法；输出仍走
    `build_role` 校验，失败重试一次，不把半成品回填到表单。
    """
    from app.shared.llm import OpenAiCompatibleClient
    from app.strategy.application.ai_templates import GenerateRoleTemplate
    from app.strategy.infrastructure.repository import SqlPlaybookRepository

    playbooks = await SqlPlaybookRepository(session).list(status="active")
    result = await _ai_result(
        GenerateRoleTemplate(OpenAiCompatibleClient()).execute(
            body.prompt, playbook_keys=[item.key for item in playbooks]
        )
    )
    await _audit(
        session,
        actor,
        action="strategy.role.ai_draft",
        subject_type="role",
        subject_id="draft",
        detail={"prompt_chars": len(body.prompt)},
    )
    await session.commit()
    return api_ok(result)


@router.post("/playbooks/ai-draft")
async def ai_playbook_draft(session: _SessionDep, actor: _ActorDep, body: AiDraftBody):
    """根据一句话生成打法模板草稿；只返回字段，不落库。"""
    from app.shared.llm import OpenAiCompatibleClient
    from app.strategy.application.ai_templates import GeneratePlaybookTemplate

    result = await _ai_result(
        GeneratePlaybookTemplate(OpenAiCompatibleClient()).execute(body.prompt)
    )
    await _audit(
        session,
        actor,
        action="strategy.playbook.ai_draft",
        subject_type="playbook",
        subject_id="draft",
        detail={"prompt_chars": len(body.prompt)},
    )
    await session.commit()
    return api_ok(result)


__all__ = ["Actor", "current_actor", "router"]

# ------------------------------------------------------------------ Trial Budget (item 635)


class TrialBudgetCreateBody(BaseModel):
    """创建一笔策略试验预算（account × 打法版本；不建资金池、不改账户资金）。"""

    account_id: UUID = Field(..., description="账户 id（agent 只能是归属自己的账户）")
    playbook_key: str = Field(..., min_length=2, max_length=64, description="打法 key")
    playbook_version: int | None = Field(None, ge=1, description="打法版本；缺省取当前版本")
    name: str = Field(..., min_length=1, max_length=80, description="试验名称")
    max_loss_per_trade: Decimal | None = Field(None, gt=0, description="单次最大亏损（元，含费用）")
    max_daily_loss: Decimal | None = Field(None, gt=0, description="单日最大亏损（元）")
    max_cumulative_loss: Decimal | None = Field(None, gt=0, description="累计最大亏损（元）")
    max_drawdown_pct: Decimal | None = Field(None, gt=0, le=1, description="最大回撤比例（0–1）")
    max_position_pct: Decimal | None = Field(None, gt=0, le=1, description="最大仓位比例（0–1）")
    max_trades_total: int | None = Field(None, ge=1, description="最大累计成交笔数")
    max_trades_per_day: int | None = Field(None, ge=1, description="单日最大成交笔数")
    deadline_at: datetime | None = Field(None, description="试验期限（带时区 ISO 时间）")
    idempotency_key: str | None = Field(None, max_length=80, description="幂等键：重放返回同一预算")
    agent_id: UUID | None = Field(None, description="owner/admin 为指定 agent 创建时可传；agent 固定为自己")


class TrialBudgetUpdateBody(BaseModel):
    """调整上限/名称/期限/打法版本（仅 active / paused；只传要改的字段）。"""

    name: str | None = Field(None, min_length=1, max_length=80)
    playbook_version: int | None = Field(None, ge=1)
    max_loss_per_trade: Decimal | None = Field(None, gt=0)
    max_daily_loss: Decimal | None = Field(None, gt=0)
    max_cumulative_loss: Decimal | None = Field(None, gt=0)
    max_drawdown_pct: Decimal | None = Field(None, gt=0, le=1)
    max_position_pct: Decimal | None = Field(None, gt=0, le=1)
    max_trades_total: int | None = Field(None, ge=1)
    max_trades_per_day: int | None = Field(None, ge=1)
    deadline_at: datetime | None = None
    clear_fields: list[str] | None = Field(
        None,
        description="显式清空的可选上限字段名列表（至少保留一条上限；name/playbook_version 不可清空）",
    )
    reason: str | None = Field(None, max_length=500, description="调整原因（写入 updated 事件）")


_TRIAL_BUDGET_CLEARABLE_FIELDS = frozenset(
    {
        "max_loss_per_trade",
        "max_daily_loss",
        "max_cumulative_loss",
        "max_drawdown_pct",
        "max_position_pct",
        "max_trades_total",
        "max_trades_per_day",
        "deadline_at",
    }
)


class TrialBudgetReasonBody(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500, description="暂停/退役原因（必填）")


class TrialBudgetResumeBody(BaseModel):
    reason: str | None = Field(None, max_length=500)


class TrialBudgetEvaluateBody(BaseModel):
    policy: dict[str, Any] | None = Field(None, description="覆盖评价门槛（min_sample 等，见 docs/trial-budget.md）")
    include_replay: bool = Field(True, description="是否调用盘中回放；不可用时显式进 gaps，不回退造数")


_TrialBudgetIdPath = Annotated[int, Path(ge=1, description="试验预算 id")]


def _trial_facts(session: AsyncSession) -> SqlTrialBudgetFacts:
    return SqlTrialBudgetFacts(session)


@router.post("/trial-budgets")
async def create_trial_budget(
    session: _SessionDep,
    actor: _ActorDep,
    body: TrialBudgetCreateBody,
):
    """创建策略试验预算（小仓试错、亏损有界；约束叠在现有风控/账务之上）。"""
    result = await CreateTrialBudget(
        SqlTrialBudgetRepository(session), _trial_facts(session)
    ).execute(
        _journal_viewer(actor),
        account_id=body.account_id,
        playbook_key=body.playbook_key,
        playbook_version=body.playbook_version,
        name=body.name,
        max_loss_per_trade=body.max_loss_per_trade,
        max_daily_loss=body.max_daily_loss,
        max_cumulative_loss=body.max_cumulative_loss,
        max_drawdown_pct=body.max_drawdown_pct,
        max_position_pct=body.max_position_pct,
        max_trades_total=body.max_trades_total,
        max_trades_per_day=body.max_trades_per_day,
        deadline_at=body.deadline_at,
        idempotency_key=body.idempotency_key,
        agent_id=body.agent_id,
    )
    budget_payload = (result.fact or {}).get("budget") or {}
    await _audit(
        session,
        actor,
        action="strategy.trial_budget.create",
        subject_type="trial_budget",
        subject_id=str(budget_payload.get("id")),
        detail={
            "account_id": budget_payload.get("account_id"),
            "agent_id": budget_payload.get("agent_id"),
            "playbook_key": budget_payload.get("playbook_key"),
            "playbook_version": budget_payload.get("playbook_version"),
            "status": budget_payload.get("status"),
            "idempotency_key": body.idempotency_key,
            "replayed": (result.fact or {}).get("replayed"),
        },
    )
    await session.commit()
    return api_ok(result.to_dict())


@router.get("/trial-budgets")
async def list_trial_budgets(
    session: _SessionDep,
    actor: _ViewerDep,
    account_id: Annotated[UUID | None, Query(description="按账户过滤")] = None,
    agent_id: Annotated[UUID | None, Query(description="按 agent 过滤")] = None,
    playbook_key: Annotated[str | None, Query(max_length=64)] = None,
    status: Annotated[str | None, Query(description="active/paused/exhausted/expired/retired")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    """试验预算列表（agent 仅自己账户 / owner 仅自己范围 / admin 全部）。"""
    result = await ListTrialBudgets(
        SqlTrialBudgetRepository(session), _trial_facts(session)
    ).execute(
        _journal_viewer(actor),
        account_id=account_id,
        agent_id=agent_id,
        playbook_key=playbook_key,
        status=status,
        limit=limit,
        offset=offset,
    )
    # 列表入口会惰性迁移已到期的 active 预算（写 expired 事件），需提交事务
    await session.commit()
    return api_ok(result.to_dict())


@router.get("/trial-budgets/{budget_id}")
async def get_trial_budget(
    session: _SessionDep,
    actor: _ViewerDep,
    budget_id: _TrialBudgetIdPath,
):
    """单笔试验预算：配置 + 实时从成交推导的指标 + 状态事件轨迹（只读）。"""
    result = await GetTrialBudget(
        SqlTrialBudgetRepository(session), _trial_facts(session)
    ).execute(_journal_viewer(actor), budget_id, include_events=True)
    # 读入口会惰性迁移到期的 active 预算为 expired（写事件），提交以落地
    await session.commit()
    return api_ok(result.to_dict())


@router.put("/trial-budgets/{budget_id}")
async def update_trial_budget(
    session: _SessionDep,
    actor: _ActorDep,
    body: TrialBudgetUpdateBody,
    budget_id: _TrialBudgetIdPath,
):
    """调整试验上限/名称/期限/打法版本（仅 active/paused，终态不可改）。"""
    fields: dict[str, Any] = {}
    for field in (
        "name",
        "playbook_version",
        "max_loss_per_trade",
        "max_daily_loss",
        "max_cumulative_loss",
        "max_drawdown_pct",
        "max_position_pct",
        "max_trades_total",
        "max_trades_per_day",
        "deadline_at",
    ):
        if field in body.model_fields_set:
            fields[field] = getattr(body, field)
    for field in body.clear_fields or []:
        if field not in _TRIAL_BUDGET_CLEARABLE_FIELDS:
            raise InvalidArgument(
                f"字段 {field} 不支持清空（仅可选上限/期限可清空）",
                code="strategy.trial_budget.invalid_clear_field",
                detail={"field": field},
            )
        if field in fields and fields[field] is not None:
            raise InvalidArgument(
                f"字段 {field} 不能同时设值与清空",
                code="strategy.trial_budget.conflicting_update",
                detail={"field": field},
            )
        fields[field] = None
    result = await UpdateTrialBudget(
        SqlTrialBudgetRepository(session), _trial_facts(session)
    ).execute(_journal_viewer(actor), budget_id, reason=body.reason, **fields)
    fact = result.fact or {}
    budget_payload = fact.get("budget") or {}
    # 更新事件 + 审计 + 业务写同一事务：审计失败则整体回滚，不留「无审计的更新」
    await _audit(
        session,
        actor,
        action="strategy.trial_budget.update",
        subject_type="trial_budget",
        subject_id=str(budget_id),
        detail={
            "changed_fields": fact.get("changed_fields"),
            "clear_fields": body.clear_fields,
            "reason": body.reason,
            "status": budget_payload.get("status"),
        },
    )
    await session.commit()
    return api_ok(result.to_dict())


@router.post("/trial-budgets/{budget_id}/pause")
async def pause_trial_budget(
    session: _SessionDep,
    actor: _ActorDep,
    body: TrialBudgetReasonBody,
    budget_id: _TrialBudgetIdPath,
):
    """暂停试验（active → paused，可恢复；不影响账户其它交易）。"""
    result = await PauseTrialBudget(
        SqlTrialBudgetRepository(session), _trial_facts(session)
    ).execute(_journal_viewer(actor), budget_id, reason=body.reason)
    fact = result.fact or {}
    budget_payload = fact.get("budget") or {}
    await _audit(
        session,
        actor,
        action="strategy.trial_budget.pause",
        subject_type="trial_budget",
        subject_id=str(budget_id),
        detail={
            "status": budget_payload.get("status"),
            "changed": fact.get("changed"),
            "reason": body.reason,
        },
    )
    await session.commit()
    return api_ok(result.to_dict())


@router.post("/trial-budgets/{budget_id}/resume")
async def resume_trial_budget(
    session: _SessionDep,
    actor: _ActorDep,
    budget_id: _TrialBudgetIdPath,
    body: TrialBudgetResumeBody | None = None,
):
    """恢复已暂停的试验（paused → active）；终态不可恢复，需另建预算。"""
    result = await ResumeTrialBudget(
        SqlTrialBudgetRepository(session), _trial_facts(session)
    ).execute(
        _journal_viewer(actor), budget_id, reason=(body.reason if body else None)
    )
    fact = result.fact or {}
    budget_payload = fact.get("budget") or {}
    await _audit(
        session,
        actor,
        action="strategy.trial_budget.resume",
        subject_type="trial_budget",
        subject_id=str(budget_id),
        detail={
            "status": budget_payload.get("status"),
            "changed": fact.get("changed"),
            "reason": body.reason if body else None,
        },
    )
    await session.commit()
    return api_ok(result.to_dict())


@router.post("/trial-budgets/{budget_id}/retire")
async def retire_trial_budget(
    session: _SessionDep,
    actor: _ActorDep,
    body: TrialBudgetReasonBody,
    budget_id: _TrialBudgetIdPath,
):
    """主动退役试验（终态，须写原因）；不删除历史，可追溯。"""
    result = await RetireTrialBudget(
        SqlTrialBudgetRepository(session), _trial_facts(session)
    ).execute(_journal_viewer(actor), budget_id, reason=body.reason)
    fact = result.fact or {}
    budget_payload = fact.get("budget") or {}
    await _audit(
        session,
        actor,
        action="strategy.trial_budget.retire",
        subject_type="trial_budget",
        subject_id=str(budget_id),
        detail={
            "status": budget_payload.get("status"),
            "changed": fact.get("changed"),
            "reason": body.reason,
        },
    )
    await session.commit()
    return api_ok(result.to_dict())


@router.post("/trial-budgets/{budget_id}/evaluate")
async def evaluate_trial_budget(
    session: _SessionDep,
    actor: _ViewerDep,
    budget_id: _TrialBudgetIdPath,
    body: TrialBudgetEvaluateBody | None = None,
):
    """评价试点：样本/风险调整指标/回放/回撤 → continue/scale_up/pause/retire 建议。

    只给建议不改状态、不强制交易；回放不可用/样本不足/权益曲线不足显式进 gaps。
    """
    result = await EvaluateTrialBudget(
        SqlTrialBudgetRepository(session),
        _trial_facts(session),
        SqlJournalRepository(session),
        SqlJournalFacts(session),
        replay_runner=IntradayReplayRunner(session),
    ).execute(
        _journal_viewer(actor),
        budget_id,
        policy=(body.policy if body else None),
        include_replay=(body.include_replay if body else True),
    )
    # 评价入口同样会惰性迁移到期预算
    await session.commit()
    return api_ok(result.to_dict())
