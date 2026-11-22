"""strategy 域 REST：Role（授权对象模板）与 Playbook（打法模板）。

两件事分清楚：
- **读**：登录的管理员或 agent 都能读（选型/展示/agent 自查都用得上）；
- **写**：admin 或 agent 本人。agent 只能写自己来源的数据（打法的 `agent_id` 由
  apikey 解析，请求体里的 `agent_id` 一律不认，见 `docs/security.md` §二）；
  预设行是公共基线，只有管理员能改。

权限沿用 identity 现有的两套依赖（`require_agent` / 后台会话），本片不新造权限点。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.identity.api.admin_deps import admin_auth_policy, require_csrf
from app.identity.api.deps import require_agent, require_user
from app.identity.application.admin_auth import AuthenticateAdminSession
from app.identity.domain.admin import AdminPrincipal
from app.identity.infrastructure.admin_repository import SqlAdminRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import get_session, session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.trace import get_trace_id
from app.strategy.application.playbooks import (
    CreatePlaybook,
    DeletePlaybook,
    GetPlaybook,
    ListPlaybooks,
    SetPlaybookShared,
    UpdatePlaybook,
)
from app.strategy.application.roles import (
    CreateRole,
    DeleteRole,
    GetRole,
    ListRoles,
    SetRoleShared,
    UpdateRole,
)
from app.strategy.infrastructure.mandate_defaults import SqlMandateDefaults
from app.strategy.infrastructure.repository import SqlPlaybookRepository, SqlRoleRepository

router = APIRouter(prefix="/api/v1/strategy", tags=["strategy"])

_SessionDep = Annotated[AsyncSession, Depends(get_session)]
_KeyPath = Annotated[str, Path(min_length=2, max_length=64, description="playbook key，如 daban")]
_NamePath = Annotated[str, Path(min_length=1, max_length=64, description="role name，如 稳健打板手")]
_StatusQuery = Annotated[str | None, Query(description="active / draft")]
_SourceQuery = Annotated[str | None, Query(description="preset / user / agent")]


# ------------------------------------------------------------------ 调用者


@dataclass(frozen=True, slots=True)
class Actor:
    """一次 strategy 写请求的调用者（admin 或 agent，二者必居其一）。"""

    actor_type: str  # admin / agent
    actor_id: str
    agent_id: int | None = None
    is_admin: bool = False


async def _admin_principal(request: Request) -> AdminPrincipal | None:
    """有后台 Cookie 才走后台会话；没有就返回 None，交给 agent 凭证。"""
    token = request.cookies.get(settings.admin_cookie_name)
    if not token:
        return None
    async with session_scope() as session:
        return await AuthenticateAdminSession(SqlAdminRepository(session)).execute(
            token, policy=admin_auth_policy()
        )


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
    identity = await require_agent(request)
    return Actor(
        actor_type="agent",
        actor_id=str(identity.agent.id),
        agent_id=identity.agent.id,
    )


_ActorDep = Annotated[Actor, Depends(current_actor)]


async def current_viewer(request: Request) -> Actor:
    """GET 专用：**还没建 agent 的登录用户**也能读公开目录。

    用户侧「新建 agent」的第一步就是选角色——这时账号下没有任何 agent，
    `require_agent` 会以 `agent.none` 拒绝，角色下拉框就永远拉不到数据。
    读接口只做可见性过滤（`viewer_agent_id=None` → 只看公开条目），不涉及写，
    因此这里放行「已登录但无 agent」的查看者；写接口仍走 `current_actor`。
    """
    try:
        return await current_actor(request)
    except NotFound as exc:
        if exc.code != "agent.none":
            raise
        user = await require_user(request)
        return Actor(actor_type="owner", actor_id=f"user:{user.user.username}")


_ViewerDep = Annotated[Actor, Depends(current_viewer)]


# ------------------------------------------------------------------ 请求体


class PlaybookCreateBody(BaseModel):
    key: str = Field(..., min_length=2, max_length=64, description="机器 key，如 daban / custom_x")
    name: str = Field(..., min_length=1, max_length=64, description="中文名，如 打板")
    template: dict[str, Any] = Field(..., description="声明式模板，至少含 mode/sizing_pct/stop_loss_pct")
    description: str | None = Field(None, max_length=2000)
    source: str | None = Field(None, description="preset / user / agent（agent 凭证调用时强制 agent）")
    agent_id: int | None = Field(None, description="仅管理员可指定；agent 调用时忽略")
    status: str | None = Field(None, description="active / draft，默认 active")


class PlaybookUpdateBody(BaseModel):
    template: dict[str, Any] | None = None
    description: str | None = Field(None, max_length=2000)
    name: str | None = Field(None, min_length=1, max_length=64)
    status: str | None = Field(None, description="active / draft")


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
    source: str | None = Field(None, description="preset / user / agent（agent 调用时强制 agent）")
    agent_id: int | None = Field(None, description="仅管理员可指定；agent 调用时忽略")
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
    tags: list[str] | None = Field(
        None, description="整组替换；传 [] 清空。不传则保留原值"
    )
    status: str | None = Field(None, description="active / draft")


class ShareBody(BaseModel):
    """分享开关：`source=agent` 的条目才可分享；预设/用户条目本来就公共（422）。"""

    shared: bool


def _provided(body: BaseModel, field: str) -> bool:
    """Pydantic v2：只有显式出现在请求体里的字段才算「要改」（区别于缺省）。"""
    return field in body.model_fields_set


# ------------------------------------------------------------------ 审计


async def _audit(
    session: AsyncSession,
    actor: Actor,
    *,
    action: str,
    subject_type: str,
    subject_id: str,
    detail: dict[str, Any],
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
            result="success",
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
        viewer_agent_id=actor.agent_id,
        viewer_is_admin=actor.is_admin,
    )
    return api_ok(result.to_dict())


@router.get("/playbooks/{key}")
async def get_playbook(session: _SessionDep, actor: _ViewerDep, key: _KeyPath):
    """单个打法详情：template 全量（agent 据此执行，不用猜参数）。他人的私有打法 404。"""
    result = await GetPlaybook(SqlPlaybookRepository(session)).execute(
        key, viewer_agent_id=actor.agent_id, viewer_is_admin=actor.is_admin
    )
    return api_ok(result.to_dict())


@router.post("/playbooks")
async def create_playbook(
    session: _SessionDep,
    actor: _ActorDep,
    body: PlaybookCreateBody,
):
    """新建打法。agent 凭证调用时 source 固定 agent、agent_id 取自 apikey。"""
    source = body.source if actor.is_admin and body.source else "agent"
    agent_id = body.agent_id if actor.is_admin else actor.agent_id
    result = await CreatePlaybook(SqlPlaybookRepository(session)).execute(
        key=body.key,
        name=body.name,
        template=body.template,
        description=body.description,
        source=source,
        agent_id=agent_id,
        status=body.status or "active",
    )
    playbook = (result.fact or {}).get("playbook") or {}
    await _audit(
        session,
        actor,
        action="strategy.playbook.create",
        subject_type="playbook",
        subject_id=str(playbook.get("key", body.key)),
        detail={"source": source, "version": playbook.get("version")},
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
        actor_is_admin=actor.is_admin,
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
        actor_agent_id=actor.agent_id,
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
        actor_agent_id=actor.agent_id,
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


# ------------------------------------------------------------------ Role


@router.get("/roles")
async def list_roles(
    session: _SessionDep,
    actor: _ViewerDep,
    status: _StatusQuery = None,
    source: _SourceQuery = None,
):
    """角色列表：公开条目 + 该 agent 自己创建的私有条目；管理员看全部。"""
    result = await ListRoles(SqlRoleRepository(session)).execute(
        status=status,
        source=source,
        viewer_agent_id=actor.agent_id,
        viewer_is_admin=actor.is_admin,
    )
    return api_ok(result.to_dict())


@router.get("/roles/{name}")
async def get_role(session: _SessionDep, actor: _ViewerDep, name: _NamePath):
    """单个角色详情。他人的私有角色 404（不泄露是否存在）。"""
    result = await GetRole(SqlRoleRepository(session)).execute(
        name, viewer_agent_id=actor.agent_id, viewer_is_admin=actor.is_admin
    )
    return api_ok(result.to_dict())


@router.post("/roles")
async def create_role(
    session: _SessionDep,
    actor: _ActorDep,
    body: RoleCreateBody,
):
    """新建自定义角色：agent 调用时 source 固定 agent、agent_id 取自 apikey（私有）。

    预设只由迁移/管理员建；agent 不能在参数里传别人的 agent_id 冒充归属。
    `mandate` 可整体省略——用配置中心的「初始配额」（`risk.default.*`），只给部分
    字段时缺的用默认补齐；更新角色（PATCH/PUT）不套默认。
    """
    source = body.source if actor.is_admin and body.source else "agent"
    role_agent_id = body.agent_id if actor.is_admin else actor.agent_id
    if source == "agent" and role_agent_id is None:
        raise InvalidArgument(
            "source=agent 时无法解析到调用者的 agent_id",
            code="strategy.role.agent_required",
        )
    result = await CreateRole(
        SqlRoleRepository(session), SqlMandateDefaults(session)
    ).execute(
        name=body.name,
        mandate=body.mandate,
        allowed_playbooks=body.allowed_playbooks,
        forbidden=body.forbidden,
        style=body.style,
        horizon=body.horizon,
        brief=body.brief,
        tags=body.tags,
        source=source,
        agent_id=role_agent_id,
        status=body.status or "active",
    )
    await _audit(
        session,
        actor,
        action="strategy.role.create",
        subject_type="role",
        subject_id=body.name,
        detail={"source": source, "allowed_playbooks": body.allowed_playbooks or []},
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
    """更新角色；预设角色只有管理员能改（agent 调它会 403）。"""
    result = await UpdateRole(SqlRoleRepository(session)).execute(
        name,
        mandate=body.mandate,
        allowed_playbooks=body.allowed_playbooks,
        forbidden=body.forbidden,
        style=body.style,
        horizon=body.horizon,
        **({"brief": body.brief} if _provided(body, "brief") else {}),
        tags=body.tags,
        status=body.status,
        new_name=body.name,
        actor_is_admin=actor.is_admin,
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
    result = await DeleteRole(SqlRoleRepository(session)).execute(
        name, actor_agent_id=actor.agent_id, actor_is_admin=actor.is_admin
    )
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
    """分享/撤回自己的角色。分享后别人能看到并选用，但仍只有作者能改。"""
    result = await SetRoleShared(SqlRoleRepository(session)).execute(
        name,
        shared=body.shared,
        actor_agent_id=actor.agent_id,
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


__all__ = ["Actor", "current_actor", "router"]
