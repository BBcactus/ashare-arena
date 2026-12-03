"""回复的投递规划：`agent.reply` → `event_delivery` 行（设计 §4.3）。

本片只规划**内部通道**，把一条回复翻译成「谁已经收到了」的账本事实：

- 单聊：agent 有 owner → `consumer_kind="user"`，`external_ref` 指回 `chat_message.id`；
- 群聊：`consumer_kind="room"`，`external_ref` 指回 `chat_room_message.id`；
- 平台公共 agent（没有 owner）不写 user 行——宁可少一行，也不记给错的人。

站内已经有消息了，所以规划即终态 `acked`（`consumed_at=acked_at=now` 由 store 补），
不需要 dispatcher 再推。

为什么只处理 `agent.reply`：`room.message` / `room.mention` 是**社交事实**（谁 @ 了谁），
不是**输出事实**。同一条回复在群里 @ 三个人会产三条 `room.mention`，拿它们当通道源
就会推三条重复消息（设计 §1「关键缺口」）。这里显式忽略，不用前缀通配。

飞书绑定派生行（`channel_binding`）属 S2，等绑定表落地后在同一个类里补一个分支，
不在这里预留空实现。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.notification.domain.ports import NotificationPort
from app.notification.infrastructure.repository import SqlNotificationRepository
from app.shared.events.application.publish import register_event_hook
from app.shared.events.domain.catalog import AGENT_REPLY_TYPE
from app.shared.events.domain.models import EventRecord, NewDelivery
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.uuid_values import optional_uuid

logger = logging.getLogger(__name__)

RepoFactory = Callable[[AsyncSession], NotificationPort]


class PlanChannelDeliveries:
    """把 `agent.reply` 规划成投递账本行；其它事件一律不碰。"""

    def __init__(self, repo_factory: RepoFactory | None = None) -> None:
        # 生产走 `SqlNotificationRepository(session)`；repo_factory 只为测试注入
        self._repo_factory: RepoFactory = repo_factory or SqlNotificationRepository

    async def execute(self, store: EventStorePort, event: EventRecord) -> list[NewDelivery]:
        """返回本次写入的规划行（空列表=不需要投递），便于测试与控制台复用。"""
        if event.type != AGENT_REPLY_TYPE:
            return []
        payload = event.payload or {}
        message_id = payload.get("message_id")
        if message_id is None:
            logger.warning("agent.reply 缺少 message_id，跳过投递规划 event=%s", event.id)
            return []

        room_id = str(payload.get("room_id") or "")
        if room_id:
            items = [self._row(event, "room", room_id, message_id)]
        else:
            owner_user_id = await self._owner_user_id(store, payload)
            if owner_user_id is None:
                # 平台公共 agent：没有 owner，就没有「用户收到」这件事
                return []
            items = [self._row(event, "user", str(owner_user_id), message_id)]

        await store.add_deliveries(items)
        return items

    async def _owner_user_id(self, store: EventStorePort, payload: dict) -> UUID | None:
        agent_id = optional_uuid(payload.get("agent_id"))
        if agent_id is None:
            return None
        session = getattr(store, "session", None)
        if session is None:
            return None
        contact = await self._repo_factory(session).agent_contact(agent_id)
        return contact.owner_user_id if contact is not None else None

    @staticmethod
    def _row(
        event: EventRecord, consumer_kind: str, consumer_id: str, message_id: object
    ) -> NewDelivery:
        return NewDelivery(
            event_id=event.id,
            consumer_kind=consumer_kind,
            consumer_id=consumer_id,
            mode="targeted",
            status="acked",
            external_ref=str(message_id),
            payload={"message_id": message_id},
        )


_planner = PlanChannelDeliveries()


async def plan_channel_deliveries(store: EventStorePort, event: EventRecord) -> None:
    """事件中枢钩子（`register_event_hook` 的签名）。

    账本是辅助事实：写失败只告警，不能让 agent 这一轮回复（已物化在控制台）
    因为投递规划挂掉而整体失败——与 `dispatch_on_event` 同一条边界。
    """
    try:
        await _planner.execute(store, event)
    except Exception:
        logger.warning(
            "投递规划失败 event=%s type=%s",
            getattr(event, "id", None),
            event.type,
            exc_info=True,
        )


# 与 dispatch.py 同一注册方向：shared 是最底层，由本域把钩子挂上去；
# main.py import 本模块即生效。
register_event_hook(plan_channel_deliveries)

__all__ = ["PlanChannelDeliveries", "plan_channel_deliveries", "register_event_hook"]
