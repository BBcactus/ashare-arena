"""回复的投递规划：`agent.reply` → `event_delivery` 行（设计 §4.3）。

把一条回复翻译成「谁该收到」的账本事实：

- 单聊：agent 有 owner → `consumer_kind="user"`，`external_ref` 指回 `chat_message.id`；
- 群聊：`consumer_kind="room"`，`external_ref` 指回 `chat_room_message.id`；
- 平台公共 agent（没有 owner）不写 user 行——宁可少一行，也不记给错的人；
- 激活了出站绑定的目标，再派生一行 `consumer_kind="feishu"`：`status="delivered"`
  留给 dispatcher 推；被 `reply_mode` 挡下时写 `status="skipped"` + `gate`，
  让控制台能回答「为什么没发」。

内部通道（user/room）规划即终态 `acked`（`consumed_at=acked_at=now` 由 store 补），
不需要 dispatcher 再推；只有外部通道行走状态机。

为什么只处理 `agent.reply`：`room.message` / `room.mention` 是**社交事实**（谁 @ 了谁），
不是**输出事实**。同一条回复在群里 @ 三个人会产三条 `room.mention`，拿它们当通道源
就会推三条重复消息（设计 §1「关键缺口」）。这里显式忽略，不用前缀通配。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.notification.domain.channels import FEISHU_CHANNEL
from app.notification.domain.delivery import outbound_gate, reply_card
from app.notification.domain.ports import ChannelPort, NotificationPort
from app.notification.infrastructure.channel_repository import SqlChannelRepository
from app.notification.infrastructure.repository import SqlNotificationRepository
from app.shared.events.application.publish import register_event_hook
from app.shared.events.domain.catalog import AGENT_REPLY_TYPE
from app.shared.events.domain.models import EventRecord, NewDelivery
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.uuid_values import optional_uuid

logger = logging.getLogger(__name__)

RepoFactory = Callable[[AsyncSession], NotificationPort]
ChannelRepoFactory = Callable[[AsyncSession], ChannelPort]


class PlanChannelDeliveries:
    """把 `agent.reply` 规划成投递账本行；其它事件一律不碰。"""

    def __init__(
        self,
        repo_factory: RepoFactory | None = None,
        channel_repo_factory: ChannelRepoFactory | None = None,
    ) -> None:
        # 生产走 `Sql*Repository(session)`；factory 只为测试注入。
        # channel_repo_factory 默认 None：不传就不规划飞书行（单测只关心内部通道时
        # 不必造绑定表）；模块底部的 `_planner` 显式注入 SqlChannelRepository。
        self._repo_factory: RepoFactory = repo_factory or SqlNotificationRepository
        self._channel_repo_factory = channel_repo_factory

    async def execute(self, store: EventStorePort, event: EventRecord) -> list[NewDelivery]:
        """返回本次写入的规划行（空列表=不需要投递），便于测试与控制台复用。"""
        if event.type != AGENT_REPLY_TYPE:
            return []
        payload = event.payload or {}
        message_id = payload.get("message_id")
        if message_id is None:
            logger.warning("agent.reply 缺少 message_id，跳过投递规划 event=%s", event.id)
            return []

        items: list[NewDelivery] = []
        room_id = str(payload.get("room_id") or "")
        agent_id = optional_uuid(payload.get("agent_id"))
        if room_id:
            items.append(self._row(event, "room", room_id, message_id))
            target_kind, target_id = "room", room_id
        else:
            owner_user_id = await self._owner_user_id(store, agent_id)
            if owner_user_id is not None:
                items.append(self._row(event, "user", str(owner_user_id), message_id))
            elif agent_id is None:
                # 连 agent 都没有，无从查绑定
                await store.add_deliveries(items)
                return items
            target_kind, target_id = "agent", str(agent_id)

        feishu = await self._feishu_row(store, event, payload, target_kind, target_id)
        if feishu is not None:
            items.append(feishu)

        await store.add_deliveries(items)
        return items

    async def _owner_user_id(
        self, store: EventStorePort, agent_id: UUID | None
    ) -> UUID | None:
        if agent_id is None:
            return None
        session = getattr(store, "session", None)
        if session is None:
            return None
        contact = await self._repo_factory(session).agent_contact(agent_id)
        return contact.owner_user_id if contact is not None else None

    async def _feishu_row(
        self,
        store: EventStorePort,
        event: EventRecord,
        payload: dict,
        target_kind: str,
        target_id: str,
    ) -> NewDelivery | None:
        """目标有激活出站绑定时派生一行；没有绑定 / 查不了库时返回 None。"""
        if self._channel_repo_factory is None:
            return None
        session = getattr(store, "session", None)
        target_uuid = optional_uuid(target_id)
        if session is None or target_uuid is None:
            return None
        try:
            binding = await self._channel_repo_factory(session).outbound_binding(
                channel=FEISHU_CHANNEL, target_kind=target_kind, target_id=target_uuid
            )
        except Exception:
            # 绑定表没迁移 / 临时查询失败：只丢外部通道这一行，内部通道照常记账。
            logger.warning(
                "出站绑定查询失败，跳过飞书投递行 event=%s target=%s/%s",
                event.id,
                target_kind,
                target_id,
                exc_info=True,
            )
            return None
        if binding is None:
            return None
        gate = outbound_gate(binding, mentions=payload.get("mentions") or [])
        return NewDelivery(
            event_id=event.id,
            consumer_kind=FEISHU_CHANNEL,
            consumer_id=binding.external_id,
            mode="targeted",
            status="skipped" if gate else "delivered",
            gate=gate,
            payload={
                "receive_id_type": (
                    "chat_id" if binding.external_type == "chat" else "open_id"
                ),
                "chat_id": binding.external_id,
                "format": "card",
                "card": reply_card(payload, title=self._title(payload, target_kind)),
            },
        )

    @staticmethod
    def _title(payload: dict, target_kind: str) -> str:
        room_name = str(payload.get("room_name") or "").strip()
        agent_name = str(payload.get("agent_name") or "").strip()
        if target_kind == "room" and room_name:
            return f"{room_name} · {agent_name}" if agent_name else room_name
        return f"{agent_name} 的回复" if agent_name else "Agent 回复"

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


_planner = PlanChannelDeliveries(
    SqlNotificationRepository, SqlChannelRepository
)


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
