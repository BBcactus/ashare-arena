"""飞书入站编排：一条归一化消息 → 该投给谁（S2，设计 §3.2）。

只做「判断」，不做「投递」：查身份、查绑定、校验归属、决定 directive / room / ignore，
产出 `InboundPlan`；真正的落库与事件投递仍然由现有 `SendDirective` /
`SendRoomMessage` 完成（api 层接线）。所以这里没有 SQL、没有事件中枢、没有飞书字段。

口径（设计 §3.2，逐条对应）：
- 未映射身份 → 拒收；已映射但 `trusted=false` → 拒收（Phase 1 只有 owner 可信）。
- 未绑定 chat → 拒收，绝不回落到「这个 agent 的 owner」。
- 绑定的 owner 与目标（agent / room）的 owner 不一致 → 拒收（防串号）。
- bot / 非文本 / 空文本 → ignore（回 200，飞书不再重试）。
- 幂等靠 `client_message_id = feishu:{message_id}`，由下游用例去重。
"""

from __future__ import annotations

from uuid import UUID

from app.notification.application.channel_identities import PairByLinkCode
from app.notification.domain.channels import (
    FEISHU_CHANNEL,
    INBOUND_ACTION_DIRECTIVE,
    INBOUND_ACTION_IGNORE,
    INBOUND_ACTION_ROOM,
    ChannelBinding,
    InboundAction,
    InboundMessage,
    InboundPlan,
    InboundRejected,
    feishu_origin,
)
from app.notification.domain.ports import ChannelPort

#: 入站消息在平台侧的统一幂等键前缀（同一条飞书消息重投只落一条 chat_message）
CLIENT_MESSAGE_PREFIX = f"{FEISHU_CHANNEL}:"

#: 无法解析成平台目标的发送者类型（飞书 `sender.sender_type`）
_BOT_SENDER_TYPES = ("app", "bot")


def inbound_event_meta(message: InboundMessage) -> dict[str, object]:
    """事件 payload 上附加的通道来源信息（可审计：知道这条指令从哪来）。"""
    return {
        "channel": message.channel,
        "external": {
            "chat_id": message.chat_id,
            "message_id": message.external_message_id,
            "sender_external_id": message.sender_external_id,
            "chat_type": message.chat_type,
        },
    }


def _reject(message: InboundMessage, reason: str, *, detail: str) -> InboundRejected:
    return InboundRejected(
        detail,
        detail={
            "reason": reason,
            "channel": message.channel,
            "chat_id": message.chat_id,
            "external_message_id": message.external_message_id,
        },
    )


class HandleFeishuInbound:
    """一条入站消息 → `InboundPlan`（纯编排，单测里用 Fake ChannelPort 跑）。"""

    def __init__(
        self, repo: ChannelPort, *, pairing: PairByLinkCode | None = None
    ) -> None:
        self.repo = repo
        self.pairing = pairing

    async def execute(self, message: InboundMessage) -> InboundPlan:
        client_message_id = f"{CLIENT_MESSAGE_PREFIX}{message.external_message_id}"
        meta = inbound_event_meta(message)

        def plan(
            action: InboundAction,
            *,
            origin: str = "",
            content: str = "",
            agent_id: UUID | None = None,
            room_id: int | None = None,
            owner_user_id: UUID | None = None,
            user_id: UUID | None = None,
            target_agent_ids: tuple[UUID, ...] | None = None,
            reason: str = "",
        ) -> InboundPlan:
            return InboundPlan(
                action=action,
                origin=origin,
                client_message_id=client_message_id,
                content=content,
                agent_id=agent_id,
                room_id=room_id,
                owner_user_id=owner_user_id,
                user_id=user_id,
                target_agent_ids=target_agent_ids,
                event_meta=meta,
                reason=reason,
            )

        # ① 不构成「人发指令」的：直接忽略（仍回 200）
        if message.sender_type in _BOT_SENDER_TYPES:
            return plan(INBOUND_ACTION_IGNORE, reason="bot_message")
        if message.message_type != "text":
            return plan(INBOUND_ACTION_IGNORE, reason="attachment_unsupported")
        text = (message.text or "").strip()
        if not text:
            return plan(INBOUND_ACTION_IGNORE, reason="empty_text")

        # ①.5 配对：整条消息就是一个配对码。必须排在身份判定之前——新用户第一
        # 次发码时还没有 channel_identity，先判身份会被 identity_unknown 拒掉。
        # 这条分支是入站唯一的写路径（建身份 + 建绑定，见设计 §4.4）。
        if self.pairing is not None and self.pairing.looks_like_code(text):
            paired = await self.pairing.attempt(message)
            if paired is not None:
                return plan(
                    INBOUND_ACTION_IGNORE,
                    reason="paired",
                    content=paired.agent_name,
                    agent_id=paired.agent_id,
                    owner_user_id=paired.user_id,
                    user_id=paired.user_id,
                )

        # ② 身份：必须是已映射、且被 owner 信任的人
        identity = await self.repo.identity_for(
            channel=message.channel, external_user_id=message.sender_external_id
        )
        if identity is None:
            raise _reject(message, "identity_unknown", detail="该飞书用户未绑定平台账号")
        if not identity.trusted:
            raise _reject(message, "identity_untrusted", detail="该飞书用户未被授予指令权限")

        # ③ 绑定：这个会话（chat_id）指向哪个 agent / 房间。单聊另查一次
        # `external_type="user"`：S4 的单聊绑定按 open_id 存（不用 session chat_id，
        # 会话续接后会变），两种口径都要认。
        bindings = list(
            await self.repo.bindings_for(
                channel=message.channel, external_type="chat", external_id=message.chat_id
            )
        )
        if message.chat_type == "p2p":
            bindings += await self.repo.bindings_for(
                channel=message.channel,
                external_type="user",
                external_id=message.sender_external_id,
            )
        active = [b for b in bindings if b.accepts_inbound]
        if not active:
            raise _reject(message, "chat_unbound", detail="这个飞书会话还没有绑定平台目标")
        if len(active) > 1:
            raise _reject(message, "binding_ambiguous", detail="这个飞书会话绑定了多个目标")

        binding = active[0]
        origin = feishu_origin(message.sender_external_id)

        if binding.target_kind == "agent":
            return await self._directive(
                message,
                binding,
                origin=origin,
                content=text,
                client_message_id=client_message_id,
                meta=meta,
                user_id=identity.user_id,
            )
        if binding.target_kind == "room":
            return await self._room(
                message,
                binding,
                origin=origin,
                content=text,
                client_message_id=client_message_id,
                meta=meta,
                user_id=identity.user_id,
            )
        raise _reject(message, "target_unsupported", detail="绑定目标类型不支持入站")

    # -- 私聊 → SendDirective -------------------------------------------------

    async def _directive(
        self,
        message: InboundMessage,
        binding: ChannelBinding,
        *,
        origin: str,
        content: str,
        client_message_id: str,
        meta: dict[str, object],
        user_id: UUID,
    ) -> InboundPlan:
        agent_id = _uuid_or_none(binding.target_id)
        if agent_id is None:
            raise _reject(message, "target_invalid", detail="绑定里的 agent_id 不是合法 UUID")
        owner = await self.repo.agent_owner(agent_id)
        if owner is None:
            raise _reject(message, "target_missing", detail="绑定的 agent 不存在")
        if owner != binding.owner_user_id:
            raise _reject(message, "owner_mismatch", detail="绑定的 owner 与 agent 的 owner 不一致")
        return InboundPlan(
            action=INBOUND_ACTION_DIRECTIVE,
            origin=origin,
            client_message_id=client_message_id,
            content=content,
            agent_id=agent_id,
            owner_user_id=binding.owner_user_id,
            user_id=user_id,
            event_meta=meta,
        )

    # -- 群聊 → SendRoomMessage ----------------------------------------------

    async def _room(
        self,
        message: InboundMessage,
        binding: ChannelBinding,
        *,
        origin: str,
        content: str,
        client_message_id: str,
        meta: dict[str, object],
        user_id: UUID,
    ) -> InboundPlan:
        if message.chat_type != "group":
            raise _reject(message, "chat_type_mismatch", detail="房间绑定只接受群聊消息")
        room_id = _int_or_none(binding.target_id)
        if room_id is None:
            raise _reject(message, "target_invalid", detail="绑定里的 room_id 不是整数")
        owner = await self.repo.room_owner(room_id)
        if owner is None:
            raise _reject(message, "target_missing", detail="绑定的房间不存在或已解散")
        if owner != binding.owner_user_id:
            raise _reject(message, "owner_mismatch", detail="绑定的 owner 与房间的 owner 不一致")

        return InboundPlan(
            action=INBOUND_ACTION_ROOM,
            origin=origin,
            client_message_id=client_message_id,
            content=content,
            room_id=room_id,
            owner_user_id=binding.owner_user_id,
            user_id=user_id,
            target_agent_ids=await self._targets(message, binding, room_id),
            event_meta=meta,
        )

    async def _targets(
        self, message: InboundMessage, binding: ChannelBinding, room_id: int
    ) -> tuple[UUID, ...] | None:
        """结构化 @ → 房间成员 agent 列表；`None` 表示「按正文解析」的老语义。

        - 没有任何 @：`None`，交给 `SendRoomMessage` 现有的 digest / 不唤醒语义；
        - `@all`：只有绑定显式 `allow_all_mention` 才展开成全房，否则落空（不唤醒）；
        - 具体 @：飞书给的是 open_id，先映射到平台用户，再取「该用户拥有且在本房间」的 agent。
        """
        if message.is_all_mention:
            if not binding.allow_all_mention:
                return ()
            return tuple(await self.repo.room_agent_ids(room_id))
        if not message.mentions:
            return None

        external_ids = [m.external_user_id for m in message.mentions if m.external_user_id]
        if not external_ids:
            return ()
        identities = await self.repo.identities_for(
            channel=message.channel, external_user_ids=external_ids
        )
        user_ids = [identity.user_id for identity in identities.values()]
        if not user_ids:
            return ()
        return tuple(await self.repo.agents_owned_in_room(room_id=room_id, user_ids=user_ids))


def _uuid_or_none(raw: str) -> UUID | None:
    try:
        return UUID(str(raw))
    except (TypeError, ValueError):
        return None


def _int_or_none(raw: str) -> int | None:
    try:
        return int(str(raw))
    except (TypeError, ValueError):
        return None
