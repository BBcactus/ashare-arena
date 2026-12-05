"""渠道配置面 · 只读管理端路由（设计 §4.2 / §9 S1）。

`/api/v1/admin/channels` 与 `/api/v1/admin/notifications/channels` **不是一回事**：
后者是通知载体（inbox / webhook / email / sms）的开关，这里是双向 IM 渠道的
应用凭据、绑定、身份与健康状态。

本片只读：四个 GET，全部要求 `notification:notification:read`（与通知管理端
同一权限点，不新增）。凭据一律掩码，响应带 `Cache-Control: no-store`。
"""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import settings
from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.notification.application.channel_admin import (
    ChannelStatus,
    ListChannelApps,
    ListChannelBindings,
    ListChannelIdentities,
    ListDeliveries,
    RetryDelivery,
)
from app.notification.application.channel_apps import (
    ImportEnvCredentials,
    ResolvedApp,
    TestChannelApp,
    UpsertChannelApp,
    describe_app,
    resolve,
)
from app.notification.application.channel_identities import (
    DeleteIdentity,
    SetIdentity,
    identity_write_item,
)
from app.notification.domain.channels import provider_spec
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.base_url import is_internal_base, public_base
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.query import reject_unknown_query_params

router = APIRouter(
    prefix="/api/v1/admin/channels",
    tags=["admin-channels"],
    dependencies=[Depends(reject_unknown_query_params)],
)

READ_PERMISSION = "notification:notification:read"
#: 段级写权限：身份写与投递重投共用。平台级凭据写另见 `WRITE_PERMISSION`
#: （`notification:*`，段级通配），两者不是一回事。
IDENTITY_WRITE_PERMISSION = "notification:notification:write"
DELIVERY_WRITE_PERMISSION = IDENTITY_WRITE_PERMISSION

_ReadDep = Annotated[AdminPrincipal, Depends(require_admin(READ_PERMISSION))]
_IdentityWriteDep = Annotated[
    AdminPrincipal, Depends(require_admin(IDENTITY_WRITE_PERMISSION))
]
_DeliveryWriteDep = Annotated[
    AdminPrincipal, Depends(require_admin(DELIVERY_WRITE_PERMISSION))
]


class IdentityUpdateBody(BaseModel):
    """只改传了的字段（设计 §4.2 身份写：trusted / display_name）。"""

    model_config = ConfigDict(extra="forbid")

    trusted: bool | None = None
    display_name: str | None = Field(default=None, max_length=255)


def _checked_provider(provider: str | None) -> str | None:
    """未知 provider 直接 422：不把拼错的渠道名当成「没数据」返回空页。"""
    if provider is None or provider == "":
        return None
    try:
        return provider_spec(provider).provider
    except ValueError as exc:
        raise InvalidArgument(
            f"未知渠道 provider: {provider}",
            code="channel.unknown_provider",
            detail={"provider": provider},
        ) from exc


def _base(request: Request) -> tuple[str, bool]:
    base = public_base(request)
    return base, is_internal_base(base)


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


@router.get("/apps")
async def list_channel_apps(request: Request, response: Response, admin: _ReadDep):
    """provider 应用状态：app_id 前 6 后 4 掩码、来源、回调 URL、缺哪些凭据。"""
    _ = admin
    _no_store(response)
    base, internal = _base(request)
    async with session_scope() as session:
        data = await ListChannelApps(
            session,
            callback_base=base,
            callback_base_is_internal=internal,
            config=settings,
        ).execute()
    return api_ok(data)


@router.get("/bindings")
async def list_channel_bindings(
    response: Response,
    admin: _ReadDep,
    provider: str | None = None,
    target_kind: str | None = None,
    target_id: str | None = None,
    user_id: UUID | None = None,
    enabled: bool | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=200)] = 50,
):
    """绑定只读列表。`user_id` 过滤绑定主人（owner），不是外部用户。"""
    _ = admin
    _no_store(response)
    async with session_scope() as session:
        data = await ListChannelBindings(
            session,
            provider=_checked_provider(provider),
            target_kind=target_kind,
            target_id=target_id,
            owner_user_id=user_id,
            enabled=enabled,
            page=page,
            page_size=page_size,
        ).execute()
    return api_ok(data)


@router.get("/identities")
async def list_channel_identities(
    response: Response,
    admin: _ReadDep,
    provider: str | None = None,
    user_id: UUID | None = None,
    trusted: bool | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=200)] = 50,
):
    """外部用户 ↔ 平台用户映射只读列表（trusted = 是否允许驱动 agent）。"""
    _ = admin
    _no_store(response)
    async with session_scope() as session:
        data = await ListChannelIdentities(
            session,
            provider=_checked_provider(provider),
            user_id=user_id,
            trusted=trusted,
            page=page,
            page_size=page_size,
        ).execute()
    return api_ok(data)


@router.patch("/identities/{identity_id}")
async def update_channel_identity(
    identity_id: int,
    body: IdentityUpdateBody,
    response: Response,
    admin: _IdentityWriteDep,
):
    """改信任状态 / 展示名。信任 = 允许这个外部账号驱动 owner 的 agent。"""
    _no_store(response)
    fields = body.model_fields_set
    async with session_scope() as session:
        before, after = await SetIdentity(session).execute(
            identity_id,
            trusted=body.trusted if "trusted" in fields else None,
            update_name="display_name" in fields,
            display_name=body.display_name,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="channel.identity.trust",
                subject_type="channel_identity",
                subject_id=str(identity_id),
                result="success",
                detail={
                    "provider": after.channel,
                    "before": {
                        "trusted": before.trusted,
                        "display_name": before.display_name,
                    },
                    "after": {
                        "trusted": after.trusted,
                        "display_name": after.display_name,
                    },
                },
            ),
        )
    return api_ok({"identity": identity_write_item(after)})


@router.delete("/identities/{identity_id}")
async def delete_channel_identity(
    identity_id: int,
    response: Response,
    admin: _IdentityWriteDep,
):
    """解除身份映射；还挂着启用中的单聊绑定则 409（先解绑，避免留下半截授权）。"""
    _no_store(response)
    async with session_scope() as session:
        identity = await DeleteIdentity(session).execute(identity_id)
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="channel.identity.unlink",
                subject_type="channel_identity",
                subject_id=str(identity_id),
                result="success",
                detail={"provider": identity.channel, "user_id": str(identity.user_id)},
            ),
        )
    return api_ok({"deleted": identity_id})


@router.get("/status")
async def channel_status(request: Request, response: Response, admin: _ReadDep):
    """渠道健康聚合：env 是否齐全、dispatcher 是否挂载、最近投递时间。"""
    _ = admin
    _no_store(response)
    base, internal = _base(request)
    async with session_scope() as session:
        data = await ChannelStatus(
            session,
            callback_base=base,
            callback_base_is_internal=internal,
            dispatch_interval_seconds=settings.delivery_dispatch_interval_seconds,
            dispatch_batch_size=settings.delivery_dispatch_batch_size,
            config=settings,
        ).execute()
    return api_ok(data)


# -- S6a 投递账本：列表 + 手动重投 -----------------------------------------


@router.get("/deliveries")
async def list_channel_deliveries(
    response: Response,
    admin: _ReadDep,
    provider: str | None = None,
    status: str | None = None,
    event_id: int | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=200)] = 50,
):
    """投递账本分页列表（五态 + 闸门原因）。`provider` 即 `consumer_kind`。"""
    _ = admin
    _no_store(response)
    async with session_scope() as session:
        data = await ListDeliveries(
            session,
            provider=provider,
            status=status,
            event_id=event_id,
            page=page,
            page_size=page_size,
        ).execute()
    return api_ok(data)


@router.post("/deliveries/{delivery_id}/retry")
async def retry_channel_delivery(
    delivery_id: int,
    response: Response,
    admin: _DeliveryWriteDep,
):
    """把失败 / 跳过的投递行放回待投队列（下一轮 dispatcher 重发）。

    只重置账本行，不直接发送：出站闸门、绑定校验与发送协议仍走 dispatcher。
    """
    _no_store(response)
    async with session_scope() as session:
        before, delivery = await RetryDelivery(session).execute(delivery_id)
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="channel.delivery.retry",
                subject_type="event_delivery",
                subject_id=str(delivery_id),
                result="success",
                detail={
                    "provider": delivery.consumer_kind,
                    "event_id": delivery.event_id,
                    "previous_status": before.status,
                    "gate": before.gate,
                },
            ),
        )
        data = {
            "id": delivery.id,
            "event_id": delivery.event_id,
            "provider": delivery.consumer_kind,
            "status": delivery.status,
            "attempts": delivery.attempts,
            "retryable": delivery.retryable,
        }
    return api_ok(data)


# -- S2 写面：应用凭据 -------------------------------------------------------

#: 写凭据要求段级通配（设计 §11）：operator 的 `notification:notification:write`
#: 不足以改平台级密钥；超管 `*` 与自建角色 `notification:*` 通过。
WRITE_PERMISSION = "notification:*"

_WriteDep = Annotated[AdminPrincipal, Depends(require_admin(WRITE_PERMISSION))]


class ChannelAppWriteBody(BaseModel):
    """`PUT /apps/{provider}`：只改传了的字段。

    - 非密文字段：不传 = 保留旧值，传空串 = 清空；
    - 密文字段：不传 / 空串 = 保留旧值，清空必须写进 `clear_secrets`；
    - `clear_secrets` 里的字段必须是该 provider 的密钥字段，否则 422。
    """

    model_config = ConfigDict(extra="forbid")

    app_id: str | None = Field(None, max_length=128)
    corp_id: str | None = Field(None, max_length=128)
    agent_id: str | None = Field(None, max_length=64)
    app_secret: str | None = Field(None, max_length=512)
    secret: str | None = Field(None, max_length=512)
    verification_token: str | None = Field(None, max_length=512)
    encrypt_key: str | None = Field(None, max_length=512)
    encoding_aes_key: str | None = Field(None, max_length=512)
    token: str | None = Field(None, max_length=512)
    enabled: bool | None = None
    callback_override: str | None = Field(None, max_length=255)
    clear_secrets: list[str] = Field(default_factory=list)


def _write_values(body: ChannelAppWriteBody, provider: str) -> dict[str, str | None]:
    """只取显式传了的字段；同时校验 `clear_secrets` 是合法的密钥字段名。"""
    spec = provider_spec(provider)
    secret_fields = {field.name for field in spec.credential_fields if field.secret}
    clear = set(body.clear_secrets)
    unknown = sorted(clear - secret_fields)
    if unknown:
        raise InvalidArgument(
            f"不能清空这些字段（不是 {provider} 的密钥字段）: {', '.join(unknown)}",
            code="channel.unknown_credential",
            detail={"provider": provider, "fields": unknown},
        )
    fields = body.model_fields_set - {"clear_secrets"}
    return {name: getattr(body, name) for name in fields}


def _describe(request: Request, app: ResolvedApp, response: Response) -> dict[str, Any]:
    _no_store(response)
    base, internal = _base(request)
    spec = provider_spec(app.provider)
    callback = app.callback_override.strip() or f"{base}{spec.callback_path}"
    return describe_app(
        app, callback_url=callback, callback_url_is_internal=internal
    )


@router.put("/apps/{provider}")
async def put_channel_app(
    provider: str,
    body: ChannelAppWriteBody,
    request: Request,
    response: Response,
    admin: _WriteDep,
):
    """保存平台级应用凭据（加密入库）；响应只有掩码，密钥不回读。"""
    checked = _checked_provider(provider)
    assert checked is not None
    values = _write_values(body, checked)
    actor = f"admin:{admin.user.username}"
    async with session_scope() as session:
        before = await resolve(session, checked, config=settings)
        app, changed = await UpsertChannelApp(session, config=settings).execute(
            checked,
            actor=actor,
            values=values,
            enabled=body.enabled,
            callback_override=body.callback_override,
            clear_secrets=tuple(body.clear_secrets),
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="channel.app.update",
                subject_type="channel_app",
                subject_id=checked,
                result="success",
                detail={
                    "changed_fields": list(changed),
                    "before_source": before.source,
                    "after_source": app.source,
                    "enabled": app.enabled,
                },
            ),
        )
    return api_ok(_describe(request, app, response))


@router.post("/apps/{provider}/import-env")
async def import_channel_app_env(
    provider: str,
    request: Request,
    response: Response,
    admin: _WriteDep,
):
    """把当前 env 里有的凭据一次性加密入库（迁移工具，幂等）。"""
    checked = _checked_provider(provider)
    assert checked is not None
    actor = f"admin:{admin.user.username}"
    async with session_scope() as session:
        app, imported = await ImportEnvCredentials(
            session, config=settings
        ).execute(checked, actor=actor)
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="channel.app.import_env",
                subject_type="channel_app",
                subject_id=checked,
                result="success",
                detail={"fields": list(imported), "source": app.source},
            ),
        )
    return api_ok(_describe(request, app, response))


@router.post("/apps/{provider}/test")
async def test_channel_app(
    provider: str,
    response: Response,
    admin: _WriteDep,
):
    """用当前生效凭据换一次 token；不写库，只落一条不含密钥的审计。"""
    checked = _checked_provider(provider)
    assert checked is not None
    async with session_scope() as session:
        result = await TestChannelApp(session, config=settings).execute(checked)
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="channel.app.test",
                subject_type="channel_app",
                subject_id=checked,
                result="success" if result["ok"] else "failed",
                detail={
                    "ok": result["ok"],
                    "error_code": result["error_code"],
                },
            ),
        )
    _no_store(response)
    return api_ok(result)
