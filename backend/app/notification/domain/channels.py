"""通道入站（飞书 S2）：绑定 / 身份 / 归一化消息的领域口径。

设计见 `docs/design/event-driven-channels-feishu.md` §3（入站）/ §4.6（绑定模型）。
这里只放**纯业务**：没有 HTTP、没有飞书字段、没有 SQL——适配器把飞书回调翻成
`InboundMessage`，应用层拿它查绑定并产出 `InboundPlan`，api 层只负责把 plan 交给
现有的 `SendDirective` / `SendRoomMessage`（不新造投递链路）。

**`feishu:` origin 的唯一构造点是本文件的 `feishu_origin()`**。
`access_for_origin` 把 `feishu:` 判成 FULL（等同人类指令，当轮可下单），所以
「谁能拼出这个字符串」就是权限边界：别的代码拼一个 `feishu:ou_xxx` 就能冒充人类指令。
`backend/tests/test_feishu_inbound.py::test_only_inbound_adapter_builds_feishu_origin`
扫全仓字面量兜住这条不变量（设计 §3.3）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from app.shared.kernel.errors import DomainError, Forbidden, Unauthorized

__all__ = [
    "CHANNEL_BINDING_DIRECTIONS",
    "FEISHU_CHANNEL",
    "FEISHU_ORIGIN_PREFIX",
    "INBOUND_ACTION_DIRECTIVE",
    "INBOUND_ACTION_IGNORE",
    "INBOUND_ACTION_ROOM",
    "TEXT_MESSAGE_TYPE",
    "ChannelBinding",
    "ChannelIdentity",
    "ChannelNotConfigured",
    "ChannelSignatureRejected",
    "InboundAction",
    "InboundMention",
    "InboundMessage",
    "InboundPlan",
    "InboundRejected",
    "feishu_origin",
]

#: 渠道标识（`chat_message.meta.channel` / 事件 payload 的 `channel` 同口径）
FEISHU_CHANNEL = "feishu"
#: 事件 origin 前缀（`shared/events/domain/models.py` 的 FULL 前缀之一）
FEISHU_ORIGIN_PREFIX = f"{FEISHU_CHANNEL}:"

#: 绑定方向：入站 / 出站 / 双向（设计 §4.6）
CHANNEL_BINDING_DIRECTIONS = ("inbound", "outbound", "both")

#: 入站消息类型：Phase 1 只收文本（设计 §3.5）
TEXT_MESSAGE_TYPE = "text"


def feishu_origin(external_user_id: str) -> str:
    """飞书发件人 → 事件 origin。**只允许入站适配器调用（安全边界，见模块注释）。**

    用发件人的 `open_id` 而不是 chat_id：同一个群里的不同人必须落成不同 origin，
    否则审计里分不清「谁下的指令」。
    """
    open_id = (external_user_id or "").strip()
    if not open_id:
        raise ValueError("feishu origin 需要非空 open_id")
    return f"{FEISHU_ORIGIN_PREFIX}{open_id}"


@dataclass(frozen=True, slots=True)
class InboundMention:
    """被 `@` 的人（飞书结构化 mentions 的一项，不是从正文里猜名字）。"""

    external_user_id: str = ""
    name: str = ""


@dataclass(frozen=True, slots=True)
class InboundMessage:
    """适配器归一化后的入站消息；应用层只认这个结构，不再碰飞书字段。"""

    channel: str
    #: 平台侧幂等键来源（飞书 `message_id`，如 `om_xxx`）
    external_message_id: str
    chat_id: str
    #: `p2p`（私聊）/ `group`（群聊）——决定走 SendDirective 还是 SendRoomMessage
    chat_type: Literal["p2p", "group"]
    sender_external_id: str
    sender_type: str = "user"
    message_type: str = TEXT_MESSAGE_TYPE
    text: str = ""
    mentions: tuple[InboundMention, ...] = ()
    #: 正文里出现了 `@all`（仅绑定显式 allow_all_mention 才展开成全房）
    is_all_mention: bool = False
    #: 飞书事件时间（`header.create_time`，毫秒时间戳字符串）；只进审计，不当 as_of
    external_created_at: str | None = None


@dataclass(frozen=True, slots=True)
class ChannelBinding:
    """一个外部会话/用户 → 平台目标的绑定（`channel_binding` 行）。"""

    id: int
    owner_user_id: UUID
    channel: str
    external_type: str  # chat | user
    external_id: str  # chat_id（oc_xxx）| open_id（ou_xxx）
    target_kind: str  # agent | room
    target_id: str
    direction: str = "both"
    enabled: bool = True
    #: 出站模式（mirror / mention_only / off，见 domain/delivery.py）
    reply_mode: str = "mirror"
    #: 是否把通知类事件也推到该通道（S4 使用；本片只读不写）
    notify: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def accepts_inbound(self) -> bool:
        return self.enabled and self.direction in ("inbound", "both")

    @property
    def accepts_outbound(self) -> bool:
        return self.enabled and self.direction in ("outbound", "both")

    @property
    def allow_all_mention(self) -> bool:
        """`@all` 是否展开成全房（默认 false，设计 §3.4）。"""
        return bool(self.metadata.get("allow_all_mention", False))


@dataclass(frozen=True, slots=True)
class ChannelIdentity:
    """外部用户 → 平台用户（`channel_identity` 行）。"""

    external_user_id: str
    user_id: UUID
    trusted: bool
    display_name: str | None = None


#: 入站消息的去向：投单聊 / 投群聊 / 不处理
InboundAction = Literal["directive", "room", "ignore"]
INBOUND_ACTION_DIRECTIVE: InboundAction = "directive"
INBOUND_ACTION_ROOM: InboundAction = "room"
INBOUND_ACTION_IGNORE: InboundAction = "ignore"


@dataclass(frozen=True, slots=True)
class InboundPlan:
    """应用层算出的「这条消息该去哪」；api 层照着它调用例，不再做判断。

    - `directive`：私聊 → `SendDirective`（单 agent，human.directive）
    - `room`：群聊 → `SendRoomMessage`（房间，按结构化 @ 唤醒）
    - `ignore`：收到但不处理（bot 回声 / 非文本 / 空文本 / 非消息事件），
      `reason` 进审计，回调仍回 200——否则飞书会一直重试。
    """

    action: InboundAction
    origin: str = ""
    client_message_id: str = ""
    content: str = ""
    agent_id: UUID | None = None
    room_id: int | None = None
    owner_user_id: UUID | None = None
    user_id: UUID | None = None
    target_agent_ids: tuple[UUID, ...] | None = None
    event_meta: dict[str, Any] = field(default_factory=dict)
    reason: str = ""


class ChannelNotConfigured(DomainError):
    """飞书回调未配置凭证：宁可 503，也不接受无法验签的请求。"""

    code = "channel.not_configured"
    http_status = 503


class ChannelSignatureRejected(Unauthorized):
    """验签失败 / 时间戳过旧 / token 不匹配 / 载荷损坏：一律 401，不透露具体哪一步。"""

    code = "channel.signature_invalid"
    http_status = 401


class InboundRejected(Forbidden):
    """绑定/身份不成立：拒收，且绝不把消息归到 owner（设计 §3.2）。"""

    code = "channel.inbound_rejected"
    http_status = 403
