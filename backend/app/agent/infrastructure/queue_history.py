"""对话历史读侧的队列可见性谓词（docs/chat-ui.md §2.5，item 549）。

为什么存在：入队接口（``POST /chat/messages`` / ``POST /rooms/{id}/messages``）
在消息落库的同一请求里就写 ``chat_message`` / ``chat_room_message`` 并建
``chat_queue_item``，源消息因此立刻进了历史读接口，同时又出现在队列面板——
同一条尚未投递的消息在对话气泡和「待发队列」各画一遍。消息仍是队列项的唯一
真相（取消/编辑/重试都指向它），所以不删行，只在历史读侧按队列状态隐藏：

- 没有队列项的普通消息（agent 回复、旧链路消息）永远可见；
- 仍有活动队列项（queued/claimed/failed）的源消息不可见；
- 全部队列项都已 ``sent`` 才作为已投递消息进入历史；
- 只剩 ``cancelled``（软取消留审计）的源消息也不可见——它从未投递，不能
  伪装成对话里已发出去的气泡（与原队列面板不展示终态口径一致）。
"""
from __future__ import annotations

from sqlalchemy import ColumnElement, exists, select

from app.agent.domain.chat_queue import (
    ACTIVE_QUEUE_STATUSES,
    ChatQueueScope,
    ChatQueueStatus,
)
from app.agent.infrastructure.models import ChatQueueItemRow


def visible_history_message(
    message_id: ColumnElement[int],
    queue_message_id: ColumnElement[int],
    *,
    scope: ChatQueueScope,
) -> ColumnElement[bool]:
    """源消息是否应出现在对话历史读接口里的 SQL 谓词。"""

    def linked(status: str | None = None) -> ColumnElement[bool]:
        stmt = select(ChatQueueItemRow.id).where(
            queue_message_id == message_id,
            ChatQueueItemRow.scope == scope.value,
        )
        if status is not None:
            stmt = stmt.where(ChatQueueItemRow.status == status)
        else:
            stmt = stmt.where(ChatQueueItemRow.status.in_(ACTIVE_QUEUE_STATUSES))
        return exists(stmt)

    has_any = exists(
        select(ChatQueueItemRow.id).where(
            queue_message_id == message_id,
            ChatQueueItemRow.scope == scope.value,
        )
    )
    has_active = linked()
    has_sent = linked(ChatQueueStatus.SENT.value)
    return ~has_any | (has_sent & ~has_active)
