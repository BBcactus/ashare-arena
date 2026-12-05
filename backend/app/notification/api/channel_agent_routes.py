"""agent 渠道绑定写面（`docs/design/channel-config-surface.md` §4.2 / §9 S3）。

路径挂在 agent 下：`/api/v1/admin/agents/{agent_id}/channels`。绑定是 **per-agent
配置**，写入口跟 agent 详情页走；`/admin/channels` 只保留只读总览与平台级凭据。

- `GET  ""`：该 agent 的绑定（外部 id 掩码）+ 各 provider 配置状态 + 可选枚举；
- `POST "/bindings"`：新建绑定；同 agent 已有启用出站绑定时先休眠旧的（多 IM 单选）；
- `PATCH "/bindings/{binding_id}"`：改 reply_mode / 启停 / 展示名；
- `DELETE "/bindings/{binding_id}"`：软解绑（`enabled=false`，历史行保留）。

权限复用通知域：读 `notification:notification:read`，写 `notification:notification:write`
（绑定不是平台密钥，不要求 `notification:*`）。密钥永远不出现在响应里，响应带
`Cache-Control: no-store`。
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict, Field

from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.notification.application.channel_bindings import (
    CreateBinding,
    DisableBinding,
    ListAgentBindings,
    UpdateBinding,
    binding_item,
)
from app.notification.domain.channels import target_type_for_external
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.query import reject_unknown_query_params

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
