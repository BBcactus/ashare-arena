"""渠道配置面 · 只读管理端路由（设计 §4.2 / §9 S1）。

`/api/v1/admin/channels` 与 `/api/v1/admin/notifications/channels` **不是一回事**：
后者是通知载体（inbox / webhook / email / sms）的开关，这里是双向 IM 渠道的
应用凭据、绑定、身份与健康状态。

本片只读：四个 GET，全部要求 `notification:notification:read`（与通知管理端
同一权限点，不新增）。凭据一律掩码，响应带 `Cache-Control: no-store`。
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response

from app.core.config import settings
from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.notification.application.channel_admin import (
    ChannelStatus,
    ListChannelApps,
    ListChannelBindings,
    ListChannelIdentities,
)
from app.notification.domain.channels import provider_spec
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

_ReadDep = Annotated[AdminPrincipal, Depends(require_admin(READ_PERMISSION))]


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
