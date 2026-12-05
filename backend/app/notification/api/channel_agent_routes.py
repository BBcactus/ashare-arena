"""agent 渠道绑定写面（`docs/design/channel-config-surface.md` §4.2 / §4.3 / §9 S3-S4）。

两个 router 共用同一套用例，按调用方身份分开挂权限：

- `router`：`/api/v1/admin/agents/{agent_id}/channels`（管理员，S3）。绑定是
  **per-agent 配置**，写入口跟 agent 详情页走；`/admin/channels` 只保留只读总览与
  平台级凭据。GET / POST /bindings / PATCH /bindings/{id} / DELETE /bindings/{id}。
- `owner_router`：`/api/v1/my/agents/{agent_id}/channels`（owner，S4）。GET /
  PATCH /bindings/{id} / DELETE /bindings/{id}，**没有 POST**——owner 的建绑定入口
  是配对码（S5），原始 `external_id` 只由管理员代配。

权限复用通知域：读 `notification:notification:read`，写 `notification:notification:write`
（绑定不是平台密钥，不要求 `notification:*`）。owner 面走 JWT + agent 归属校验
（越权 404）。密钥永远不出现在响应里，响应带 `Cache-Control: no-store`。
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict, Field

from app.identity.api.admin_deps import require_admin
from app.identity.api.deps import UserDep
from app.identity.domain.admin import AdminPrincipal
from app.notification.application.channel_bindings import (
    CreateBinding,
    DisableBinding,
    ListAgentBindings,
    UpdateBinding,
    binding_item,
)
from app.notification.application.channel_identities import (
    IssueLinkCode,
    LinkCodeIssued,
    RevokeLinkCode,
)
from app.notification.domain.channels import target_type_for_external
from app.notification.infrastructure.channel_repository import SqlChannelRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import NotFound
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import to_beijing_iso

router = APIRouter(
    prefix="/api/v1/admin/agents/{agent_id}/channels",
    tags=["admin-agent-channels"],
    dependencies=[Depends(reject_unknown_query_params)],
)

READ_PERMISSION = "notification:notification:read"
WRITE_PERMISSION = "notification:notification:write"

_ReadDep = Annotated[AdminPrincipal, Depends(require_admin(READ_PERMISSION))]
_WriteDep = Annotated[AdminPrincipal, Depends(require_admin(WRITE_PERMISSION))]


class BindingCreateBody(BaseModel):
    """新增绑定：`target_type` 是配置面的叫法，落库存成 `external_type`。"""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=32)
    target_type: str = Field(min_length=1, max_length=16)
    #: 私聊填 open_id（ou_xxx），群填 chat_id（oc_xxx）
    target_id: str = Field(min_length=1, max_length=512)
    reply_mode: str = Field(default="mirror", max_length=32)
    enabled: bool = True
    external_name: str | None = Field(default=None, max_length=255)


class BindingUpdateBody(BaseModel):
    """只改传了的字段；都不传 = 读一次当前状态（幂等不报错）。"""

    model_config = ConfigDict(extra="forbid")

    reply_mode: str | None = Field(default=None, max_length=32)
    enabled: bool | None = None
    #: 是否把该会话也作为通知通道（设计 §4.2「改镜像策略 / notify / 启用」）
    notify: bool | None = None
    external_name: str | None = Field(default=None, max_length=255)


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


@router.get("")
async def list_agent_channel_bindings(
    agent_id: UUID,
    response: Response,
    admin: _ReadDep,
):
    """该 agent 的渠道绑定列表（外部 id 掩码）+ provider 配置状态。"""
    _ = admin
    _no_store(response)
    async with session_scope() as session:
        data = await ListAgentBindings(session).execute(agent_id)
    return api_ok(data)


@router.post("/bindings")
async def create_agent_channel_binding(
    agent_id: UUID,
    body: BindingCreateBody,
    response: Response,
    admin: _WriteDep,
):
    """新建绑定。成功时返回掩码后的绑定行 + 被休眠的旧绑定条数。"""
    _no_store(response)
    async with session_scope() as session:
        binding, deactivated = await CreateBinding(session).execute(
            agent_id,
            provider=body.provider,
            target_type=body.target_type,
            target_id=body.target_id,
            reply_mode=body.reply_mode,
            enabled=body.enabled,
            external_name=body.external_name,
            actor_id=admin.user.id,
            actor=f"admin:{admin.user.username}",
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="channel.bind",
                subject_type="channel_binding",
                subject_id=str(binding.id),
                result="success",
                detail={
                    "agent_id": str(agent_id),
                    "provider": binding.channel,
                    "external_type": binding.external_type,
                    "target_kind": binding.target_kind,
                    "target_id": binding.target_id,
                    "target_type": target_type_for_external(binding.external_type),
                    "reply_mode": binding.reply_mode,
                    "enabled": binding.enabled,
                    "deactivated_bindings": deactivated,
                },
            ),
        )
    return api_ok(
        {
            "binding": binding_item(binding),
            "deactivated_bindings": deactivated,
        }
    )


@router.patch("/bindings/{binding_id}")
async def update_agent_channel_binding(
    agent_id: UUID,
    binding_id: int,
    body: BindingUpdateBody,
    response: Response,
    admin: _WriteDep,
):
    """改镜像策略 / 启停 / 展示名；启用时同样「开新关旧」。"""
    _no_store(response)
    fields = body.model_fields_set
    async with session_scope() as session:
        binding, deactivated = await UpdateBinding(session).execute(
            agent_id,
            binding_id,
            reply_mode=body.reply_mode if "reply_mode" in fields else None,
            enabled=body.enabled if "enabled" in fields else None,
            notify=body.notify if "notify" in fields else None,
            update_name="external_name" in fields,
            external_name=body.external_name,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="channel.binding.update",
                subject_type="channel_binding",
                subject_id=str(binding.id),
                result="success",
                detail={
                    "agent_id": str(agent_id),
                    "provider": binding.channel,
                    "after": {
                        "reply_mode": binding.reply_mode,
                        "enabled": binding.enabled,
                        "notify": binding.notify,
                        "external_name": binding.external_name,
                    },
                    "deactivated_bindings": deactivated,
                },
            ),
        )
    return api_ok({"binding": binding_item(binding)})


@router.delete("/bindings/{binding_id}")
async def delete_agent_channel_binding(
    agent_id: UUID,
    binding_id: int,
    response: Response,
    admin: _WriteDep,
):
    """软解绑：`enabled=false`；行保留，审计可追。"""
    _no_store(response)
    async with session_scope() as session:
        binding = await DisableBinding(session).execute(agent_id, binding_id)
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="channel.unbind",
                subject_type="channel_binding",
                subject_id=str(binding.id),
                result="success",
                detail={
                    "agent_id": str(agent_id),
                    "binding_id": binding.id,
                    "provider": binding.channel,
                    "external_type": binding.external_type,
                    "target_kind": binding.target_kind,
                },
            ),
        )
    return api_ok({"binding": binding_item(binding)})


# -- S4 owner 面：`/api/v1/my/agents/{agent_id}/channels` ---------------------
#
# 与 admin 面共用同一套用例，差别只有两点（设计 §4.3）：
# 1. **归属校验按 agent 主人**：不是自己的 agent 一律 404（`agent.not_owned`），
#    不确认存在性；绑定是不是这个 agent 的由用例层再查一次。
# 2. **没有 `POST /bindings`**：owner 的建绑定入口是配对码（S5）。按原始
#    `external_id` 直接建绑定只保留给管理员代配——否则 owner 能填别人的 chat_id。
#
# 审计 `actor_type=owner`、`actor_id=用户名`；detail 不含外部 id 明文。

owner_router = APIRouter(
    prefix="/api/v1/my/agents/{agent_id}/channels",
    tags=["me-agent-channels"],
    dependencies=[Depends(reject_unknown_query_params)],
)

_OwnerDep = UserDep


class OwnerBindingUpdateBody(BaseModel):
    """owner 能改的三项：镜像策略 / 通知开关 / 启停；不给改外部 id 与展示名。"""

    model_config = ConfigDict(extra="forbid")

    reply_mode: str | None = Field(default=None, max_length=32)
    notify: bool | None = None
    enabled: bool | None = None


async def _require_own_agent(session, user, agent_id: UUID) -> None:
    """路径里的 agent 必须归当前用户；平台公共 agent（owner 为空）同样 404。"""
    owner = await SqlChannelRepository(session).agent_owner(agent_id)
    if owner is None or owner != user.user.id:
        raise NotFound("agent 不存在", code="agent.not_owned")


@owner_router.get("")
async def my_agent_channel_bindings(
    agent_id: UUID,
    response: Response,
    user: _OwnerDep,
):
    """我的 agent 的渠道绑定（外部 id 掩码）+ 可用 provider + 我的身份状态。"""
    _no_store(response)
    async with session_scope() as session:
        await _require_own_agent(session, user, agent_id)
        data = await ListAgentBindings(session).execute(agent_id)
    return api_ok(data)


@owner_router.patch("/bindings/{binding_id}")
async def update_my_agent_channel_binding(
    agent_id: UUID,
    binding_id: int,
    body: OwnerBindingUpdateBody,
    response: Response,
    user: _OwnerDep,
):
    """改镜像策略 / 通知 / 启停；启用时同样「开新关旧」。"""
    _no_store(response)
    fields = body.model_fields_set
    async with session_scope() as session:
        await _require_own_agent(session, user, agent_id)
        binding, deactivated = await UpdateBinding(session).execute(
            agent_id,
            binding_id,
            reply_mode=body.reply_mode if "reply_mode" in fields else None,
            enabled=body.enabled if "enabled" in fields else None,
            notify=body.notify if "notify" in fields else None,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="channel.binding.update",
                subject_type="channel_binding",
                subject_id=str(binding.id),
                result="success",
                detail={
                    "agent_id": str(agent_id),
                    "provider": binding.channel,
                    "after": {
                        "reply_mode": binding.reply_mode,
                        "enabled": binding.enabled,
                        "notify": binding.notify,
                    },
                    "deactivated_bindings": deactivated,
                },
            ),
        )
    return api_ok({"binding": binding_item(binding)})


@owner_router.delete("/bindings/{binding_id}")
async def delete_my_agent_channel_binding(
    agent_id: UUID,
    binding_id: int,
    response: Response,
    user: _OwnerDep,
):
    """软解绑：`enabled=false`；行保留，审计可追。"""
    _no_store(response)
    async with session_scope() as session:
        await _require_own_agent(session, user, agent_id)
        binding = await DisableBinding(session).execute(agent_id, binding_id)
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="channel.unbind",
                subject_type="channel_binding",
                subject_id=str(binding.id),
                result="success",
                detail={
                    "agent_id": str(agent_id),
                    "binding_id": binding.id,
                    "provider": binding.channel,
                    "external_type": binding.external_type,
                    "target_kind": binding.target_kind,
                },
            ),
        )
    return api_ok({"binding": binding_item(binding)})


class LinkCodeCreateBody(BaseModel):
    """生成配对码：只定渠道和会话类型，外部 id 由「消息从哪来」决定。"""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=32)
    #: user = 单聊（open_id）/ chat = 群（chat_id），与绑定表的 external_type 同口径
    external_type: str = Field(min_length=1, max_length=16)


def _link_code_item(issued: LinkCodeIssued) -> dict:
    """配对码是 bearer secret：只在这里（创建响应）回一次原文，列表永不回。"""
    return {
        "code": issued.code,
        "provider": issued.provider,
        "external_type": issued.external_type,
        "expires_at": to_beijing_iso(issued.expires_at),
        "deep_link": issued.deep_link,
    }


@router.post("/link-codes")
async def create_agent_link_code(
    agent_id: UUID,
    body: LinkCodeCreateBody,
    response: Response,
    admin: _WriteDep,
):
    """管理员替 owner 生成一次性配对码（把码发到目标会话即可完成绑定）。"""
    _no_store(response)
    async with session_scope() as session:
        issued = await IssueLinkCode(session).execute(
            agent_id,
            provider=body.provider,
            external_type=body.external_type,
            actor_id=admin.user.id,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="channel.link_code.create",
                subject_type="channel_link_code",
                # 配对码本身绝不进审计（bearer secret），只记归属与用途
                subject_id=str(agent_id),
                result="success",
                detail={
                    "agent_id": str(agent_id),
                    "provider": issued.provider,
                    "external_type": issued.external_type,
                    "expires_at": to_beijing_iso(issued.expires_at),
                },
            ),
        )
    return api_ok({"link_code": _link_code_item(issued)})


@router.delete("/link-codes/{code}")
async def revoke_agent_link_code(
    agent_id: UUID,
    code: str,
    response: Response,
    admin: _WriteDep,
):
    """撤销未使用的配对码；已消费/已过期/不存在都回同一个 404。"""
    _no_store(response)
    async with session_scope() as session:
        owner = await SqlChannelRepository(session).agent_owner(agent_id)
        if owner is None:
            raise NotFound("agent 不存在", code="agent.not_owned")
        await RevokeLinkCode(session).execute(agent_id, code, user_id=owner)
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="channel.link_code.revoke",
                subject_type="channel_link_code",
                subject_id=str(agent_id),
                result="success",
                detail={"agent_id": str(agent_id)},
            ),
        )
    return api_ok({"revoked": True})


@owner_router.post("/link-codes")
async def create_my_agent_link_code(
    agent_id: UUID,
    body: LinkCodeCreateBody,
    response: Response,
    user: _OwnerDep,
):
    """owner 自己生成配对码：不知道 open_id 也能把当前会话连到自己的 agent。"""
    _no_store(response)
    async with session_scope() as session:
        await _require_own_agent(session, user, agent_id)
        issued = await IssueLinkCode(session).execute(
            agent_id,
            provider=body.provider,
            external_type=body.external_type,
            actor_id=user.user.id,
            owner_only_user_id=user.user.id,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="channel.link_code.create",
                subject_type="channel_link_code",
                subject_id=str(agent_id),
                result="success",
                detail={
                    "agent_id": str(agent_id),
                    "provider": issued.provider,
                    "external_type": issued.external_type,
                    "expires_at": to_beijing_iso(issued.expires_at),
                },
            ),
        )
    return api_ok({"link_code": _link_code_item(issued)})


@owner_router.delete("/link-codes/{code}")
async def revoke_my_agent_link_code(
    agent_id: UUID,
    code: str,
    response: Response,
    user: _OwnerDep,
):
    """撤销自己的、未使用的配对码。"""
    _no_store(response)
    async with session_scope() as session:
        await _require_own_agent(session, user, agent_id)
        await RevokeLinkCode(session).execute(agent_id, code, user_id=user.user.id)
        await audit_record(
            session,
            AuditRecord(
                actor_type="owner",
                actor_id=user.username,
                action="channel.link_code.revoke",
                subject_type="channel_link_code",
                subject_id=str(agent_id),
                result="success",
                detail={"agent_id": str(agent_id)},
            ),
        )
    return api_ok({"revoked": True})
