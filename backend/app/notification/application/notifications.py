"""通知用例：列表 / 未读数 / 已读（`docs/notification.md` §五）。

只做「取数 + 分页口径 + 归属校验」，SQL 在 `infrastructure/repository.py`。
归属校验统一返回 `None` → api 层转 404 `notification.not_found`：
**别人的通知 id 与不存在的 id 表现一致**，不泄露存在性。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from app.notification.domain.models import SEVERITY_LABELS, Notification
from app.notification.domain.ports import NotificationPort
from app.shared.kernel.errors import NotFound
from app.shared.kernel.pagination import clamp, page_meta
from app.shared.kernel.time import now_utc

NOT_FOUND_CODE = "notification.not_found"


def _missing() -> NotFound:
    return NotFound("通知不存在", code=NOT_FOUND_CODE)


@dataclass(slots=True)
class ListNotifications:
    """某人某一页通知；`page` 越界时按最后一页回数据（不返回空页）。"""

    repo: NotificationPort

    async def execute(
        self,
        user_id: UUID,
        *,
        unread_only: bool = False,
        kind: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        page, page_size = clamp(page, page_size)
        items, total = await self.repo.list_for_user(
            user_id,
            unread_only=unread_only,
            kind=kind,
            page=page,
            page_size=page_size,
        )
        meta = page_meta(page, page_size, total)
        if meta["page"] != page:
            # 越界页：用收敛后的页码重取一次，别让「第 99 页」返回空列表还说自己在第 3 页
            items, _ = await self.repo.list_for_user(
                user_id,
                unread_only=unread_only,
                kind=kind,
                page=meta["page"],
                page_size=page_size,
            )
        return {"items": [item.to_fact() for item in items], **meta}


@dataclass(slots=True)
class CountUnread:
    """未读数：总数 + 按 severity 分组（前端铃铛按 P0 高亮）。"""

    repo: NotificationPort

    async def execute(self, user_id: UUID) -> dict[str, Any]:
        counts = await self.repo.unread_counts(user_id)
        # 三个严重度都给出：0 是「确实没有未读」，不是缺数据
        by_severity = {
            str(int(severity)): int(counts.get(int(severity), 0))
            for severity in SEVERITY_LABELS
        }
        return {"total": sum(by_severity.values()), "by_severity": by_severity}


@dataclass(slots=True)
class MarkNotificationRead:
    """置已读；已读再点返回原 `read_at`（幂等）。"""

    repo: NotificationPort

    async def execute(self, user_id: UUID, notification_id: int) -> Notification:
        row = await self.repo.mark_read(user_id, notification_id, now=now_utc())
        if row is None:
            raise _missing()
        return row


@dataclass(slots=True)
class MarkAllNotificationsRead:
    """把「自己的」未读全部置已读，返回本次更新条数（别人的一条不动）。"""

    repo: NotificationPort

    async def execute(self, user_id: UUID, *, now: datetime | None = None) -> dict[str, int]:
        updated = await self.repo.mark_all_read(user_id, now=now or now_utc())
        return {"updated": updated}
