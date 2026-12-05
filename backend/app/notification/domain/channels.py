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
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from app.shared.kernel.errors import DomainError, Forbidden, Unauthorized

__all__ = [
    "APP_SECRET_COLUMNS",
    "CAPABILITY_DIRECT_INBOUND",
    "CAPABILITY_DIRECT_OUTBOUND",
    "CAPABILITY_NOTIFY",
    "CAPABILITY_ROOM_INBOUND",
    "CAPABILITY_ROOM_OUTBOUND",
    "CHANNEL_APP_SOURCES",
    "CHANNEL_APP_SOURCE_DATABASE",
    "CHANNEL_APP_SOURCE_ENV",
    "CHANNEL_APP_SOURCE_NONE",
    "CHANNEL_APP_STATES",
    "CHANNEL_APP_STATE_CONFIGURED",
    "CHANNEL_APP_STATE_ENABLED",
    "CHANNEL_APP_STATE_UNCONFIGURED",
    "CHANNEL_BINDING_DIRECTIONS",
    "CHANNEL_LINK_CODE_ALPHABET",
    "CHANNEL_LINK_CODE_LENGTH",
    "CHANNEL_LINK_CODE_TTL_MINUTES",
    "CHANNEL_PROVIDERS",
    "CHANNEL_TARGET_TYPES",
    "FEISHU_CHANNEL",
    "FEISHU_ORIGIN_PREFIX",
    "FEISHU_PROVIDER_SPEC",
    "INBOUND_ACTION_DIRECTIVE",
    "INBOUND_ACTION_IGNORE",
    "INBOUND_ACTION_ROOM",
    "PROVIDER_SPECS",
    "TARGET_TYPE_GROUP",
    "TARGET_TYPE_USER",
    "TEXT_MESSAGE_TYPE",
    "WECOM_CHANNEL",
    "WECOM_PROVIDER_SPEC",
    "ChannelApp",
    "ChannelAppSecretMissing",
    "ChannelBinding",
    "ChannelBindingConflict",
    "ChannelIdentity",
    "ChannelIdentityInUse",
    "ChannelLinkCode",
    "ChannelLinkCodeInvalid",
    "ChannelNotConfigured",
    "ChannelProviderUnconfigured",
    "ChannelSignatureRejected",
    "CredentialField",
    "InboundAction",
    "InboundMention",
    "InboundMessage",
    "InboundPlan",
    "InboundRejected",
    "ProviderSpec",
    "external_type_for_target",
    "feishu_origin",
    "normalize_link_code",
    "provider_spec",
    "target_type_for_external",
]

#: 渠道标识（`chat_message.meta.channel` / 事件 payload 的 `channel` 同口径）
FEISHU_CHANNEL = "feishu"
#: 事件 origin 前缀（`shared/events/domain/models.py` 的 FULL 前缀之一）
FEISHU_ORIGIN_PREFIX = f"{FEISHU_CHANNEL}:"
#: 企微（S6 接入消息链路；S1 只出现在配置面）
WECOM_CHANNEL = "wecom"
#: 配置面列出的 provider（顺序即页面卡片顺序）
CHANNEL_PROVIDERS = (FEISHU_CHANNEL, WECOM_CHANNEL)

#: 凭据来源：加密入库为主（database），env 只在库里没有该 provider 时兜底
CHANNEL_APP_SOURCE_ENV = "env"
CHANNEL_APP_SOURCE_DATABASE = "database"
CHANNEL_APP_SOURCE_NONE = "none"
CHANNEL_APP_SOURCES = (
    CHANNEL_APP_SOURCE_ENV,
    CHANNEL_APP_SOURCE_DATABASE,
    CHANNEL_APP_SOURCE_NONE,
)

#: 应用三态（设计 §2）：凭据不全 = unconfigured；齐全未启用 = configured；启用 = enabled
CHANNEL_APP_STATE_UNCONFIGURED = "unconfigured"
CHANNEL_APP_STATE_CONFIGURED = "configured"
CHANNEL_APP_STATE_ENABLED = "enabled"
CHANNEL_APP_STATES = (
    CHANNEL_APP_STATE_UNCONFIGURED,
    CHANNEL_APP_STATE_CONFIGURED,
    CHANNEL_APP_STATE_ENABLED,
)

#: 能力位：前端据此禁用不支持的绑定组合（设计 §8.3）
CAPABILITY_DIRECT_INBOUND = "direct_inbound"
CAPABILITY_DIRECT_OUTBOUND = "direct_outbound"
CAPABILITY_ROOM_INBOUND = "room_inbound"
CAPABILITY_ROOM_OUTBOUND = "room_outbound"
CAPABILITY_NOTIFY = "notify"

#: 绑定方向：入站 / 出站 / 双向（设计 §4.6）
CHANNEL_BINDING_DIRECTIONS = ("inbound", "outbound", "both")

#: agent 管理页「绑哪个目标」的两类选择：私聊用户 / 群会话（设计 §4.2）。
#: 存库仍是 `external_type`（user|chat），`target_type` 只是配置面的叫法——
#: 「群」对用户是 group，对飞书载荷是 chat，别让两套词在代码里混着走。
TARGET_TYPE_USER = "user"
TARGET_TYPE_GROUP = "group"
CHANNEL_TARGET_TYPES = (TARGET_TYPE_USER, TARGET_TYPE_GROUP)
_EXTERNAL_TYPE_BY_TARGET = {TARGET_TYPE_USER: "user", TARGET_TYPE_GROUP: "chat"}

#: 配对码字母表：去掉易混的 `0/O/1/I`，统一大写（设计 §3.2 / glossary「配对码」）。
#: 32 字符 × 12 位 ≈ 60 bit，10 分钟有效期内不可暴力猜中。
CHANNEL_LINK_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
CHANNEL_LINK_CODE_LENGTH = 12
#: 短期 bearer secret；过期不续，撤销即删行（设计 §3.2）
CHANNEL_LINK_CODE_TTL_MINUTES = 10


def normalize_link_code(text: str) -> str | None:
    """把一条消息文本识别成配对码；不像码就返回 `None`（走普通入站判定）。

    只认「整条消息就是码」——不做前缀解析：任何更宽松的匹配都会让正常聊天里
    恰好出现的字母串被当成 bearer secret 消费掉。
    """
    candidate = (text or "").strip().upper()
    if len(candidate) != CHANNEL_LINK_CODE_LENGTH:
        return None
    if any(char not in CHANNEL_LINK_CODE_ALPHABET for char in candidate):
        return None
    return candidate


def external_type_for_target(target_type: str) -> str:
    """配置面的 target_type → 存库的 external_type；未知值直接报错，不猜。"""
    try:
        return _EXTERNAL_TYPE_BY_TARGET[target_type]
    except KeyError as exc:
        raise ValueError(f"未知绑定目标类型: {target_type}") from exc


def target_type_for_external(external_type: str) -> str:
    """存库的 external_type → 配置面的 target_type（列表回显用）。"""
    return TARGET_TYPE_USER if external_type == "user" else TARGET_TYPE_GROUP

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
    #: 外部会话展示名（管理端只读列表用；入站判定不看它）
    external_name: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    #: 绑定主人的登录名（管理端列表的 join 投影；入站判定用 owner_user_id）
    owner_username: str | None = None
    #: 配置来源：manual（管理员代配）/ code（配对码）/ inbound（入站自动建）
    source: str = "manual"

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
    #: 行 id 与渠道：入站判定用不到，管理端只读列表要展示与定位
    id: int | None = None
    channel: str = ""
    created_at: datetime | None = None
    #: 平台用户登录名（管理端列表的 join 投影）
    username: str | None = None
    #: manual（管理员代配）/ code（配对码）/ inbound（入站自动建）
    source: str = "manual"


@dataclass(frozen=True, slots=True)
class ChannelLinkCode:
    """一次性配对码（`channel_link_code` 行，设计 §3.2）。

    码本身就是 bearer secret：创建时回显一次，之后任何列表/详情/审计都不出现。
    这里保留明文是因为消费时要按主键查行（库里也是明文码）——每次查询都走
    `code` 主键，不联表（飞书回调 3 秒预算）。
    """

    code: str
    provider: str
    user_id: UUID
    target_kind: str
    target_id: str
    external_type: str  # chat（群）| user（单聊）
    expires_at: datetime
    binding_id: int | None = None
    consumed_at: datetime | None = None
    created_at: datetime | None = None

    def is_usable(self, *, provider: str, now: datetime) -> bool:
        return (
            self.provider == provider
            and self.consumed_at is None
            and self.expires_at > now
        )


@dataclass(frozen=True, slots=True)
class ChannelApp:
    """`channel_app` 行（设计 §3.1）：凭据**密文** + 启用状态。

    密文只在 `channel_apps` 应用层经 `secret_box` 解密成 `ResolvedApp`；本 dataclass
    不持有明文字段，避免它在日志/异常里被顺手打出来。
    """

    provider: str
    app_id: str = ""
    agent_id: str = ""
    secret_enc: str = ""
    verification_token_enc: str = ""
    encrypt_key_enc: str = ""
    encoding_aes_key_enc: str = ""
    token_enc: str = ""
    enabled: bool = True
    callback_override: str = ""
    updated_by: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None


#: 凭据字段（请求/响应名）→ `channel_app` 密文列
APP_SECRET_COLUMNS: dict[str, str] = {
    "app_secret": "secret_enc",
    "verification_token": "verification_token_enc",
    "encrypt_key": "encrypt_key_enc",
    "encoding_aes_key": "encoding_aes_key_enc",
    "token": "token_enc",
}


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


@dataclass(frozen=True, slots=True)
class CredentialField:
    """一个应用凭据字段：前端表单由它驱动，后端按 `name` 读 env / 解密列。

    `name` 是契约名（飞书 `app_id` / 企微 `corp_id`），不是 env 变量名——
    env 映射在应用层（`application/channel_apps.py`），领域层不认识 Settings。
    """

    name: str
    label: str
    secret: bool = False
    required: bool = True


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    """一个 IM provider 的静态声明：凭据字段、回调路径、能力位（设计 §8.3）。

    差异（验签算法、消息格式、token 获取、群能力）由 adapter 实现；配置面
    只认 `spec`，企微因此是第二个 adapter，不是第二套页面。
    """

    provider: str
    label: str
    callback_path: str
    credential_fields: tuple[CredentialField, ...]
    #: 能力位：direct_inbound / direct_outbound / room_inbound / room_outbound / notify
    supports: frozenset[str]


FEISHU_PROVIDER_SPEC = ProviderSpec(
    provider=FEISHU_CHANNEL,
    label="飞书",
    callback_path=f"/api/v1/channels/{FEISHU_CHANNEL}/events",
    credential_fields=(
        CredentialField("app_id", "App ID"),
        CredentialField("app_secret", "App Secret", secret=True),
        CredentialField("verification_token", "Verification Token", secret=True),
        # encrypt_key 缺省时飞书回调不加密（验签仍走 verification_token），不是必填
        CredentialField("encrypt_key", "Encrypt Key", secret=True, required=False),
    ),
    supports=frozenset(
        {
            CAPABILITY_DIRECT_INBOUND,
            CAPABILITY_DIRECT_OUTBOUND,
            CAPABILITY_ROOM_INBOUND,
            CAPABILITY_ROOM_OUTBOUND,
            CAPABILITY_NOTIFY,
        }
    ),
)

WECOM_PROVIDER_SPEC = ProviderSpec(
    provider=WECOM_CHANNEL,
    label="企业微信",
    callback_path=f"/api/v1/channels/{WECOM_CHANNEL}/events",
    credential_fields=(
        CredentialField("corp_id", "Corp ID"),
        CredentialField("agent_id", "Agent ID"),
        CredentialField("secret", "Secret", secret=True),
        CredentialField("token", "Token", secret=True),
        CredentialField("encoding_aes_key", "EncodingAESKey", secret=True),
    ),
    # 自建应用回调不覆盖群消息：没有 room_inbound（设计 §8.2）
    supports=frozenset(
        {
            CAPABILITY_DIRECT_INBOUND,
            CAPABILITY_DIRECT_OUTBOUND,
            CAPABILITY_ROOM_OUTBOUND,
            CAPABILITY_NOTIFY,
        }
    ),
)

PROVIDER_SPECS = (FEISHU_PROVIDER_SPEC, WECOM_PROVIDER_SPEC)
_PROVIDER_SPECS_BY_NAME = {spec.provider: spec for spec in PROVIDER_SPECS}


def provider_spec(provider: str) -> ProviderSpec:
    """按 provider 取 spec；未知 provider 由 api 层转 422（不猜一个默认 spec）。"""
    spec = _PROVIDER_SPECS_BY_NAME.get(provider)
    if spec is None:
        raise ValueError(f"未知渠道 provider: {provider!r}")
    return spec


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


class ChannelAppSecretMissing(DomainError):
    """`CHANNEL_SECRET_KEY` 未配置：渠道凭据不能加密/解密。

    B 口径下凭据主存储是 `channel_app` 的 Fernet 密文（设计 §5.2）。主密钥只进
    env，缺失时**拒绝写入**、读取按未配置处理，绝不降级明文。
    """

    code = "channel.secret_key_missing"
    http_status = 503


class ChannelBindingConflict(DomainError):
    """同一外部会话在同方向已有启用中的绑定（部分唯一索引兜底，S3 用它回 409）。"""

    code = "channel.binding_conflict"
    http_status = 409


class ChannelProviderUnconfigured(DomainError):
    """该 provider 的应用凭据没配全，绑定不可写（S3 写前校验）。

    和 `ChannelNotConfigured` 的区别：那是**入站处理**时发现凭据缺失（503，
    上游暂时不可用），这里是**配置动作**本身不成立（409，先把凭据配好再来绑）。
    前端据此把「新增绑定」置灰并链到 `/admin/channels`。
    """

    code = "channel.provider_unconfigured"
    http_status = 409


class ChannelLinkCodeInvalid(DomainError):
    """配对码不存在 / 已过期 / 已消费 / provider 不匹配：一律按无效处理。

    入站链路把它翻成固定文案的拒收，不区分具体原因——区分了等于给暴力猜测
    一个免费的口径探测器。
    """

    code = "channel.link_code_invalid"
    http_status = 404


class ChannelIdentityInUse(DomainError):
    """身份还挂着启用中的「单聊」绑定，先解绑再解除映射。"""

    code = "channel.identity_in_use"
    http_status = 409
