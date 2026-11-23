"""用户侧通知 REST（`docs/notification.md` §五）。

走**用户会话**（`UserDep`），不加新权限点：通知是发给自己的东西，登录即可读。
口径：只看得到 `recipient_user_id == 当前用户` 的行；别人的 id 一律 404
（`notification.not_found`），跟不存在表现一致，不泄露存在性。
"""
from __future__ import annotations

from fastapi import APIRouter, Query

from app.identity.api.deps import UserDep
from app.notification.application.notifications import (
    CountUnread,
    ListNotifications,
    MarkAllNotificationsRead,
    MarkNotificationRead,
)
from app.notification.infrastructure.repository import SqlNotificationRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.pagination import MAX_PAGE_SIZE
from app.shared.kernel.time import to_beijing_iso

router = APIRouter(prefix="/api/v1", tags=["notification"])


@router.get("/my/notifications")
async def my_notifications(
    user: UserDep,
    unread_only: bool = Query(False, description="只看未读"),
    kind: str | None = Query(None, description="模板类型：risk_alert / bust / contest / anomaly"),
    page: int = Query(1, ge=1, description="页码，从 1 起"),
    page_size: int = Query(20, ge=1, le=MAX_PAGE_SIZE, description="每页条数"),
):
    """我的站内信（id 倒序，后端分页）。"""
    async with session_scope() as session:
        fact = await ListNotifications(
            SqlNotificationRepository(session)
        ).execute(
            user.user.id,
            unread_only=unread_only,
            kind=kind,
            page=page,
            page_size=page_size,
        )
    return api_ok(fact)


@router.get("/my/notifications/unread-count")
async def my_unread_count(user: UserDep):
    """未读数：总数 + 按 severity 分组（前端铃铛据此决定红点颜色）。"""
    async with session_scope() as session:
        fact = await CountUnread(SqlNotificationRepository(session)).execute(
            user.user.id
        )
    return api_ok(fact)


@router.post("/my/notifications/read-all")
async def mark_all_read(user: UserDep):
    """全部已读：只影响自己，返回本次更新条数。"""
    async with session_scope() as session:
        fact = await MarkAllNotificationsRead(
            SqlNotificationRepository(session)
        ).execute(user.user.id)
    return api_ok(fact)


@router.post("/my/notifications/{notification_id}/read")
async def mark_read(user: UserDep, notification_id: int):
    """单条已读（幂等）：已读再点返回原 `read_at`。"""
    async with session_scope() as session:
        row = await MarkNotificationRead(
            SqlNotificationRepository(session)
        ).execute(user.user.id, notification_id)
    return api_ok(
        {
            "id": row.id,
            "read_at": to_beijing_iso(row.read_at),
        }
    )
