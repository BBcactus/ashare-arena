"""身份接入领域模型（`docs/data-model.md` §3、`docs/security.md`）。

身份只来自「绑定」不来自请求体：工具永远不看请求里的 `agent_id`，
只认 `apikey/session → principal → agent`。因此这里把三者定义成不可变值对象，
mandate 是**硬约束**（越权直接拒单），不是建议。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from app.shared.kernel.time import to_beijing_iso


class PrincipalKind(StrEnum):
    OWNER = "owner"  # 平台主人（admin 通道）
    USER = "user"  # 普通用户（前端账号密码登录）
    AGENT = "agent"  # agent（apikey 接入 MCP）


class AgentStatus(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    DISABLED = "disabled"


class AutoLevel(StrEnum):
    """历史授权档位（L0 只读 / L1 半自动 / L2 全自动）。

    item 480 起不再参与下单裁决——held 与 owner 指令同权，agent 一律全自动；
    字段保留只给房间可达性/后台展示用，改它不会再限制下单。
    """

    L0 = "L0"
    L1 = "L1"
    L2 = "L2"


class AccessLevel(StrEnum):
    """当次授权：owner 指令 full / 平台事件 held。

    item 480 起两者同权下单：凡是能挂单的时段都能下，只受账户 mandate 约束；
    撤单同样受交易所撤单锁约束（见 item 129 / 478 / 480）。"""

    FULL = "full"
    HELD = "held"


class SessionKind(StrEnum):
    WAKE = "wake"
    CHAT = "chat"
    BRIDGE = "bridge"


class AgentEngine(StrEnum):
    """agent 绑定的执行端（`docs/agent-lifecycle.md` §2）。"""

    CLAUDE = "claude"
    CODEX = "codex"
    DSH = "dsh"
    WORKBUDDY = "workbuddy"
    OTHER = "other"

    @classmethod
    def parse(cls, value: str | None) -> AgentEngine | None:
        """兼容未知引擎名：识别不了按 other 处理，不抛错。"""
        if not value:
            return None
        try:
            return cls(value.strip().lower())
        except ValueError:
            return cls.OTHER


class ApiKeyStatus(StrEnum):
    ACTIVE = "active"
    REVOKED = "revoked"
    EXPIRED = "expired"


@dataclass(frozen=True, slots=True)
class Mandate:
    """授权对象（`agent-cycle-and-arena.md` §二 Role）。"""

    max_position_pct: Decimal
    max_gross_pct: Decimal
    max_daily_loss_pct: Decimal
    max_trades_per_day: int

    def __post_init__(self) -> None:
        for name, value in (
            ("max_position_pct", self.max_position_pct),
            ("max_gross_pct", self.max_gross_pct),
            ("max_daily_loss_pct", self.max_daily_loss_pct),
        ):
            if not (Decimal(0) < value <= Decimal(1)):
                raise ValueError(f"{name} 必须在 (0, 1] 区间，当前 {value}")
        if self.max_trades_per_day < 0:
            raise ValueError("max_trades_per_day 不能为负")


@dataclass(frozen=True, slots=True)
class Principal:
    id: UUID
    kind: PrincipalKind
    display_name: str
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Agent:
    """agent 身份 + mandate。`principal_id` 指向它的 principal 行。"""

    id: UUID
    principal_id: UUID
    name: str
    role: str
    mandate: Mandate
    status: AgentStatus
    auto_level: AutoLevel
    autoexec_enabled: bool
    memory_namespace: str
    engine: AgentEngine | None = None  # 绑定的执行端；None=未绑定
    engine_bound_at: datetime | None = None
    owner_user_id: UUID | None = None  # 归属用户（principal kind=user）；NULL=平台公共 agent
    #: **主打法**：prompt 拼装 / 预设订阅 / 风控读的就是这一个（`agent.playbook_id`）。
    playbook_id: int | None = None
    #: agent 级能力覆盖（item 274 片5）：None = 跟随角色的 capabilities；
    #: 非 None 时整份替换角色能力。item 436 后不影响工具可见性，只影响 `can_trade` 等执行判据。
    capabilities_override: tuple[str, ...] | None = None
    #: 附加打法（`agent_playbook_link`）：只作参考清单，不参与 prompt 与风控判定。
    #: 主打法永远不会出现在这里（服务层归一，见 `UpdateAgentProfile`）。
    additional_playbook_ids: tuple[int, ...] = ()
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # 软删水位：有历史的 agent 删除时只置这个 + status=disabled，行留着供历史追溯。
    # None = 活着；列表默认按它过滤（`include_deleted=true` 才返回已删的）。
    deleted_at: datetime | None = None

    @property
    def tradable(self) -> bool:
        return self.status == AgentStatus.ACTIVE

    @property
    def can_write(self) -> bool:
        return self.auto_level == AutoLevel.L2 and self.tradable


@dataclass(frozen=True, slots=True)
class UserAccount:
    """用户在平台上的登录身份（`principal(kind=user)` 的凭据）。

    与 agent 的 principal 分开：agent 用 `sk-xxx` 接入 MCP，用户用账号密码换 JWT 访问前端。
    """

    id: UUID
    principal_id: UUID
    username: str
    display_name: str
    status: str = "active"
    #: JWT 失效水位（`docs/security.md` §一）：改口令 / 管理员重置时 +1，
    #: 签发时写进 token 的 `ver`，请求回库比对不等即 401。加列前签发的 token
    #: 没有 `ver`，按 0 处理——账号没改过口令时继续有效。
    token_version: int = 0
    #: agent 凭据水位：管该用户名下的 apikey 与未兑换配对码。口令重置默认也 +1
    #: （全量轮换）；显式选择「保留 agent 凭据」时不动，旧 apikey/配对码继续可用。
    credential_version: int = 0
    last_login_at: datetime | None = None
    created_at: datetime | None = None

    @property
    def active(self) -> bool:
        return self.status == "active"

    def to_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "principal_id": self.principal_id,
            "username": self.username,
            "display_name": self.display_name,
            "status": self.status,
            "last_login_at": to_beijing_iso(self.last_login_at) if self.last_login_at else None,
            "created_at": to_beijing_iso(self.created_at) if self.created_at else None,
        }


@dataclass(frozen=True, slots=True)
class ApiKey:
    id: int
    principal_id: UUID
    name: str
    status: ApiKeyStatus
    expires_at: datetime | None
    last_used_at: datetime | None
    created_at: datetime | None = None
    revoked_at: datetime | None = None
    #: 签发时 owner 的 `user_account.credential_version`（迁移 `20261295_cred_version_split`）。
    #: owner 口令重置且选择轮换 agent 凭据时 +1，本 key 随即失效（`auth.apikey_stale`）。
    user_credential_version: int = 0


@dataclass(frozen=True, slots=True)
class PairingCode:
    """一次性配对码（24h 有效），只存 hash。"""

    id: int
    principal_id: UUID
    agent_id: UUID | None
    code_hash: str
    expires_at: datetime
    used_at: datetime | None
    engine: AgentEngine | None = None
    created_at: datetime | None = None
    #: 签发时 owner 的 `user_account.credential_version`；未兑换的码在口令重置
    #:（且选择轮换凭据）后同样失效。
    user_credential_version: int = 0


@dataclass(frozen=True, slots=True)
class PrincipalSession:
    """一次唤醒/对话一个 session，token 只存 hash（明文只在 bind 响应出现一次）。"""

    session_id: str
    principal_id: UUID
    agent_id: UUID | None
    kind: SessionKind
    origin: str
    access: AccessLevel
    run_id: int | None
    revoked_at: datetime | None
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class AgentIdentity:
    """认证结果：一个 apikey 对应的 agent 身份 + 当次授权。"""

    principal: Principal
    agent: Agent
    api_key_id: int | None = None
    user_id: UUID | None = None  # 走用户 JWT 选 agent 时记下是谁（审计归因）
    #: 连接建立时这份凭证绑定的 owner 与当时的水位（SSE 长连接复查用）。
    #: JWT → `token_version`；apikey → `credential_version`。
    #: None = 无版本绑定的凭证（dev 兜底 / 平台 agent 的 owner 通道 key），不复查。
    auth_user_id: UUID | None = None
    auth_version: int | None = None
    #: 用户 access JWT 的 `jti`（item 224 会话撤销锚点）：SSE 复查据此回 `user_session`
    #: 确认未撤销。None = 旧形态 token（无 `jti`，兼容窗口内仅按水位复查）或非用户 JWT。
    auth_jti: str | None = None

    @property
    def is_owner(self) -> bool:
        """凭证是不是「人」这边给的：用户 JWT，或本地 dev 无凭证兜底。

        判据是 `api_key_id is None`——apikey 通道必定带 key id，JWT 与 dev 通道都不带。
        下单授权用它区分「谁有资格按 full 走」：**agent 的 apikey 永远不是 owner**，
        否则 agent 省略 `X-Arena-Session` 头就能把自己提升成 full（绕过每日自主额度）。
        """
        return self.api_key_id is None
