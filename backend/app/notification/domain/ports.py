"""通知仓储端口（domain 层，零框架依赖）。

`infrastructure/repository.py` 用 PostgreSQL 实现；application 用例与事件分发只依赖本协议，
测试用内存 Fake 替换。
"""
from __future__ import annotations

from datetime import datetime
from typing import Protocol

from app.notification.domain.models import AgentContact, Notification


class NotificationPort(Protocol):
    """站内信读写 + 分发所需的归属查询。"""

    # -- 写 ---------------------------------------------------------------

    async def add(self, notification: Notification) -> Notification | None:
        """插入一条通知；`dedupe_key` 冲突时返回 `None`（幂等，不抛错）。"""

    async def mark_read(
        self, user_id: int, notification_id: int, *, now: datetime
    ) -> Notification | None:
        """置为已读；已读再点返回原行（`read_at` 不变）。不属于该用户返回 `None`。"""

    async def mark_all_read(self, user_id: int, *, now: datetime) -> int:
        """把该用户全部未读置已读，返回本次更新条数。"""

    # -- 读 ---------------------------------------------------------------

    async def list_for_user(
        self,
        user_id: int,
        *,
        unread_only: bool = False,
        kind: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Notification], int]:
        """某一页通知 + 总数（总数不受 page 影响）。"""

    async def unread_counts(self, user_id: int) -> dict[int, int]:
        """未读数按 severity 分组：`{0: 2, 1: 8}`；没读到的严重度不补 0。"""

    # -- 分发用 -----------------------------------------------------------

    async def agent_contact(self, agent_id: int) -> AgentContact | None:
        """agent 的显示名 + owner（跨域只读投影）。"""

    async def agent_id_for_account(self, account_id: int) -> int | None:
        """账户 → 当前在用它的 agent（风控事件不带 agent_id 时兜底解析）。

        先看 `capital_account.owner_agent_id`（比赛账户 / 显式归属），
        再看 `agent_account_binding` 里未撤销的绑定。
        """
