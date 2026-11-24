"""管理端通知通道（`docs/admin-console.md` §3.4，`docs/notification.md` §五）。

四个端点：

- `GET  /admin/notifications`          全站通知检索（收件人 / 类型 / 严重度 / 已读 / 通道 / 时间）
- `GET  /admin/notifications/stats`    总数、未读数、按 kind / severity / channel 分组
- `POST /admin/notifications/test`     发一条链路自检消息（默认发给自己）
- `GET  /admin/notifications/channels` 四个通道的启用与配置状态

读用 `notification:notification:read`，发测试用 `notification:notification:write`；
`viewer` 没有读权限——全站通知包含别人的风控与爆仓消息，不是只读角色该看的。
"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.core.config import settings
from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.notification.application.admin import (
    KNOWN_CHANNELS,
    KNOWN_KINDS,
    ListAdminNotifications,
    ListChannels,
    NotificationStats,
    SendTestNotification,
)
from app.notification.domain.models import NotificationKind
from app.notification.infrastructure.repository import SqlNotificationRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.domain.models import Severity
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.pagination import attach_pagination
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import to_utc

router = APIRouter(
    prefix="/api/v1/admin/notifications", tags=["admin-notifications"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

READ_PERMISSION = "notification:notification:read"
WRITE_PERMISSION = "notification:notification:write"

_ReadDep = Annotated[AdminPrincipal, Depends(require_admin(READ_PERMISSION))]
_WriteDep = Annotated[AdminPrincipal, Depends(require_admin(WRITE_PERMISSION))]


class SendTestBody(BaseModel):
    """`kind` 留成可选只为让 OpenAPI 说清「只有 test 被接受」，用例里照样硬校验。"""

    recipient_user_id: int | None = Field(
        default=None,
        ge=1,
        description="不传 = 发给当前管理员（按用户名匹配 user_account）",
    )
    kind: str = Field(default=NotificationKind.TEST, description="只能是 test")
    severity: int = Field(
        default=int(Severity.P2),
        ge=0,
        le=2,
        description="0=P0 / 1=P1 / 2=P2；默认 P2，自检不该点亮别人的 P0 红点",
    )


def _checked_kind(kind: str | None) -> str | None:
    if kind is None:
        return None
    if kind not in KNOWN_KINDS:
        raise InvalidArgument(
            "未知的通知类型",
            code="notification.kind_invalid",
            detail={"kind": kind, "allowed": list(KNOWN_KINDS)},
        )
    return kind


def _checked_channel(channel: str | None) -> str | None:
    if channel is None:
        return None
    if channel not in KNOWN_CHANNELS:
        raise InvalidArgument(
            "未知的投递通道",
            code="notification.channel_invalid",
            detail={"channel": channel, "allowed": list(KNOWN_CHANNELS)},
        )
    return channel


def _bounds(since: datetime | None, until: datetime | None) -> tuple[datetime | None, datetime | None]:
    """裸时间按北京时间理解（`docs/time-semantics.md`），再统一成 UTC 比较。"""
    start = to_utc(since) if since is not None else None
    end = to_utc(until) if until is not None else None
    if start is not None and end is not None and start > end:
        raise InvalidArgument(
            "since 不能晚于 until",
            code="notification.time_range_invalid",
            detail={"since": since.isoformat(), "until": until.isoformat()},
        )
    return start, end


@router.get("")
async def list_notifications(
    admin: _ReadDep,
    recipient_user_id: Annotated[int | None, Query(ge=1)] = None,
    kind: Annotated[str | None, Query()] = None,
    severity: Annotated[int | None, Query(ge=0, le=2)] = None,
    read: Annotated[bool | None, Query()] = None,
    channel: Annotated[str | None, Query()] = None,
    since: Annotated[datetime | None, Query()] = None,
    until: Annotated[datetime | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    start, end = _bounds(since, until)
    async with session_scope() as session:
        fact = await ListAdminNotifications(SqlNotificationRepository(session)).execute(
            recipient_user_id=recipient_user_id,
            kind=_checked_kind(kind),
            severity=severity,
            read=read,
            channel=_checked_channel(channel),
            since=start,
            until=end,
            page=page,
            page_size=page_size,
        )
    return api_ok(
        attach_pagination(fact, key="items", page=page, page_size=page_size, total=fact.get("total"))
    )


@router.get("/stats")
async def notification_stats(
    admin: _ReadDep,
    since: Annotated[datetime | None, Query()] = None,
    until: Annotated[datetime | None, Query()] = None,
) -> dict[str, Any]:
    start, end = _bounds(since, until)
    async with session_scope() as session:
        fact = await NotificationStats(SqlNotificationRepository(session)).execute(
            since=start, until=end
        )
    return api_ok(fact)


@router.post("/test")
async def send_test_notification(
    body: SendTestBody, admin: _WriteDep
) -> dict[str, Any]:
    async with session_scope() as session:
        fact = await SendTestNotification(SqlNotificationRepository(session)).execute(
            admin_username=admin.user.username,
            recipient_user_id=body.recipient_user_id,
            kind=body.kind,
            severity=body.severity,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="notification.test.send",
                subject_type="user_account",
                subject_id=str(fact["recipient_user_id"]),
                result="success",
                detail={
                    "notification_id": fact["id"],
                    "kind": fact["kind"],
                    "severity": fact["severity"],
                    "channel": fact["channel"],
                },
            ),
        )
    return api_ok(fact)


@router.get("/channels")
async def list_channels(admin: _ReadDep) -> dict[str, Any]:
    return api_ok(ListChannels(settings).execute())
