"""身份接入的持久化表（`docs/data-model.md` §3）。

`principal` 是「谁」（owner 或 agent），`agent` 是「以 agent 身份操作时的 mandate」，
`apikey` / `pairing_code` 是凭据，`principal_session` 是当次授权。
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.infra.columns import ID, PCT, TEXT, TZ
from app.shared.infra.db import Base


class IdentityUuidMap(Base):
    """Lookup for pre-cutover audit targets. New identities need no legacy mapping."""

    __tablename__ = "identity_uuid_map"

    kind: Mapped[str] = mapped_column(TEXT, primary_key=True)
    legacy_id: Mapped[int] = mapped_column(ID, primary_key=True)
    value: Mapped[uuid.UUID] = mapped_column(Uuid, unique=True, nullable=False)


class Principal(Base):
    """主体：owner（人）或 agent（外部可执行实体）。"""

    __tablename__ = "principal"
    __table_args__ = (Index("ix_principal_kind", "kind"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    kind: Mapped[str] = mapped_column(TEXT, nullable=False)  # owner | agent
    display_name: Mapped[str] = mapped_column(TEXT, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class Agent(Base):
    """agent 身份 + mandate（授权对象）。agent 无权自改这些字段。"""

    __tablename__ = "agent"
    __table_args__ = (
        UniqueConstraint("principal_id"),
        # 名字只在「活着的 agent」之间唯一：软删的行留着追溯历史，不能继续占名字，
        # 否则删掉的 agent 会让同名重建永远 409。部分唯一索引替代原来的全表 UNIQUE。
        Index(
            "uq_agent_name_active",
            "name",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index("ix_agent_status", "status"),
        Index("ix_agent_owner", "owner_user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    principal_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
    role: Mapped[str] = mapped_column(TEXT, nullable=False)  # 稳健打板手 / 趋势跟随…
    max_position_pct: Mapped[float] = mapped_column(PCT, nullable=False, server_default=text("0.20"))
    max_gross_pct: Mapped[float] = mapped_column(PCT, nullable=False, server_default=text("1.00"))
    max_daily_loss_pct: Mapped[float] = mapped_column(
        PCT, nullable=False, server_default=text("0.03")
    )
    max_trades_per_day: Mapped[int] = mapped_column(ID, nullable=False, server_default=text("5"))
    # 已退役（item 480）：held 每日自主笔数闸删除，代码不再读写本列。
    # 列保留只因本片不改 schema；server_default 让存量行保持原值、新行照常插入。
    max_held_orders_per_day: Mapped[int] = mapped_column(
        ID, nullable=False, server_default=text("10")
    )
    playbook_id: Mapped[int | None] = mapped_column(ID)
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'active'"))
    auto_level: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'L2'"))
    autoexec_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    memory_namespace: Mapped[str] = mapped_column(TEXT, nullable=False)
    # 绑定的执行端（claude/codex/dsh/workbuddy/other）；NULL = 未绑定。
    # 换引擎只改这里，记忆/笔记/计划/交割单全挂 agent_id，不受影响。
    engine: Mapped[str | None] = mapped_column(TEXT)
    engine_bound_at: Mapped[datetime | None] = mapped_column(TZ)
    # 归属用户（principal kind=user）；NULL = 平台公共 agent（dev/历史数据）
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    # agent 级能力覆盖（item 274 片5）：NULL = 跟随角色（历史行为）。
    # 非 NULL 时整份替换角色的 capabilities，用于「只给这一个 agent 开通 strategy.config」，
    # 不污染同角色的其他 agent。写入口只有后台 `PATCH /admin/agents/{id}/capabilities`。
    capabilities_override: Mapped[list[str] | None] = mapped_column(JSONB)
    # 软删水位（有历史的 agent 才走到这里）；NULL = 活着。
    deleted_at: Mapped[datetime | None] = mapped_column(TZ)


class AgentPlaybookLink(Base):
    """agent 的**附加打法**（item 122）：主打法仍在 `agent.playbook_id`。

    为什么要单独一张表：一个 agent 可以同时参考多套打法，但 prompt 拼装、预设订阅、
    风控只认**一个**主（`agent.playbook_id`），所以主不是一个外键数组，附加才用关联表。
    `(agent_id, playbook_id)` 直接做复合主键——关联行没有自身属性，不需要代理 id。

    两个 FK 都 `ondelete=CASCADE`：删 agent 或删打法时关联行跟着走，不留孤儿。
    这也是 identity 唯一一处指向 strategy 的外键：主绑定刻意保持「只存 id、不建 FK」
    的旧口径（跨域解耦），附加表只承载展示/参考，建 FK 换来的是删除一致性。
    """

    __tablename__ = "agent_playbook_link"
    __table_args__ = (
        # 迁移 `20261215_agent_playbook_link` 建的：按打法反查关联的 agent。
        Index("ix_agent_playbook_link_playbook", "playbook_id"),
    )

    agent_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("agent.id", ondelete="CASCADE"), primary_key=True
    )
    playbook_id: Mapped[int] = mapped_column(
        ID, ForeignKey("playbook.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class UserAccount(Base):
    """用户登录凭证：账号密码 → JWT（agent 侧仍用 sk-xxx apikey，两条路互不影响）。"""

    __tablename__ = "user_account"
    __table_args__ = (
        UniqueConstraint("principal_id"),
        UniqueConstraint("username"),
        Index("ix_user_account_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    principal_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    username: Mapped[str] = mapped_column(TEXT, nullable=False)
    password_hash: Mapped[str] = mapped_column(TEXT, nullable=False)
    display_name: Mapped[str] = mapped_column(TEXT, nullable=False)
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'active'"))
    #: JWT 失效水位（迁移 `20261293_user_token_version`）：改口令 / 重置时自增，
    #: 旧 token 里的 `ver` 随之落伍，全部会话立即失效。
    token_version: Mapped[int] = mapped_column(ID, nullable=False, server_default=text("0"))
    #: agent 凭据水位（迁移 `20261295_cred_version_split`）：管 apikey/配对码；
    #: 口令重置默认也 +1，选择保留 agent 凭据时不动。
    credential_version: Mapped[int] = mapped_column(
        ID, nullable=False, server_default=text("0")
    )
    last_login_at: Mapped[datetime | None] = mapped_column(TZ)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class UserSession(Base):
    """用户会话撤销表（item 224，迁移 `20261317_user_session`）。

    一行 = 一张已签发的 access JWT 的撤销锚点：`id` 即 JWT 的 `jti`。同一次登录派生的
    轮换共享 `family_id`（刷新族）；refresh 明文**不落库**，只存 HMAC-SHA256
    （`refresh_hash`，密钥口径见 `identity/application/user_sessions.py`）。
    部分唯一索引只约束「未撤销行哈希唯一」：轮换后旧行保留哈希供重用检测，
    不与新行的哈希抢占唯一位。过期/撤销行按 `expires_at` 保留期批量回收。
    """

    __tablename__ = "user_session"
    __table_args__ = (
        Index("ix_user_session_user_expires", "user_id", "expires_at"),
        Index(
            "uq_user_session_refresh_active",
            "refresh_hash",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("user_account.id", ondelete="CASCADE"), nullable=False
    )
    family_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    refresh_hash: Mapped[str] = mapped_column(TEXT, nullable=False)
    device_label: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("''")
    )
    #: HMAC 化来源 IP（`opaque_ip` 口径，不落明文）；无从判定落 NULL。
    ip_token: Mapped[str | None] = mapped_column(TEXT)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
    last_used_at: Mapped[datetime | None] = mapped_column(TZ)
    #: 刷新截止（refresh TTL 落到行上；access 自身的 `exp` 更短，由 JWT 把关）。
    expires_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(TZ)
    revoke_reason: Mapped[str | None] = mapped_column(TEXT)


class AuthThrottle(Base):
    """认证节流状态（VULN-05）：失败锁定或固定窗口配额，按 key 一行。

    key 形如 `user-login:username:<name>` / `user-login:ip:<ip-hmac>` /
    `register:ip:<ip-hmac>`（拼接函数在 `identity/domain/throttle.py`；IP 先经
    `opaque_ip` 变成定长 HMAC，不落明文）。行按 `updated_at` 保留期清扫，
    见 `SqlAuthThrottle.cleanup_expired`。
    并发靠行锁（`SELECT ... FOR UPDATE`）串行化，跨进程 / 多实例生效。
    """

    __tablename__ = "auth_throttle"
    __table_args__ = (Index("ix_auth_throttle_updated_at", "updated_at"),)

    key: Mapped[str] = mapped_column(TEXT, primary_key=True)
    #: 失败锁定维度=窗口内失败次数；固定窗口配额维度=窗口内已消费次数。
    failures: Mapped[int] = mapped_column(ID, nullable=False, server_default=text("0"))
    window_started_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    locked_until: Mapped[datetime | None] = mapped_column(TZ)
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ApiKey(Base):
    """长效调用凭证：只存 sha256 hash，明文只在签发响应出现一次。"""

    __tablename__ = "apikey"
    __table_args__ = (
        UniqueConstraint("key_hash"),
        Index("ix_apikey_principal", "principal_id", "status"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    principal_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    key_hash: Mapped[str] = mapped_column(TEXT, nullable=False)
    name: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'default'"))
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'active'"))
    expires_at: Mapped[datetime | None] = mapped_column(TZ)
    last_used_at: Mapped[datetime | None] = mapped_column(TZ)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    revoked_at: Mapped[datetime | None] = mapped_column(TZ)
    #: 签发时 owner 的 `user_account.credential_version`（迁移 `20261295_cred_version_split`）；
    #: 与当前版本不等 → 该 key 已因口令重置（轮换 agent 凭据）失效。
    user_credential_version: Mapped[int] = mapped_column(
        ID, nullable=False, server_default=text("0")
    )


class PairingCode(Base):
    """一次性配对码：24h 过期，换到 apikey 即失效。"""

    __tablename__ = "pairing_code"
    __table_args__ = (
        UniqueConstraint("code_hash"),
        Index("ix_pairing_code_agent", "agent_id", "used_at"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    principal_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    code_hash: Mapped[str] = mapped_column(TEXT, nullable=False)
    engine: Mapped[str | None] = mapped_column(TEXT)  # 这个码发给哪个 CLI
    expires_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(TZ)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    #: 签发时 owner 的 `user_account.credential_version`；未兑换的码在口令重置
    #:（且选择轮换凭据）后同样失效。
    user_credential_version: Mapped[int] = mapped_column(
        ID, nullable=False, server_default=text("0")
    )


class PrincipalSession(Base):
    """每次唤醒/对话一个 session；token 只存 hash，跑完 revoke。"""

    __tablename__ = "principal_session"
    __table_args__ = (
        Index("ix_principal_session_agent", "agent_id", "created_at"),
        Index("ix_principal_session_principal", "principal_id"),
    )

    session_id: Mapped[str] = mapped_column(TEXT, primary_key=True)
    principal_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(TEXT, nullable=False)  # wake/chat/bridge
    origin: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'event'")
    )  # owner/event/schedule/agenda
    access: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'held'")
    )  # full/held
    token_hash: Mapped[str | None] = mapped_column(TEXT)
    run_id: Mapped[int | None] = mapped_column(ID)
    revoked_at: Mapped[datetime | None] = mapped_column(TZ)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class BridgeChannel(Base):
    """各 agent 的桥接通道（webhook/sse/poll + 在线状态）。"""

    __tablename__ = "bridge_channel"
    __table_args__ = (Index("ix_bridge_channel_agent", "agent_id", "status"),)

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(TEXT, nullable=False)  # webhook/sse/poll
    endpoint: Mapped[str | None] = mapped_column(TEXT)
    status: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'disconnected'")
    )  # connected/disconnected
    last_seen_at: Mapped[datetime | None] = mapped_column(TZ)
    #: listener 自报的版本与能力（心跳带上），用于前端提示「该更新了 / 缺功能」
    listener_version: Mapped[str | None] = mapped_column(TEXT)
    #: 本机技能包版本（item 199）：listener 读取 `~/.claude/skills/ashare-arena/manifest.json`
    #: 后随心跳上报；服务端拿当前包版本比对，落后就在「我的 agent」/对话页头提示。
    skill_version: Mapped[str | None] = mapped_column(TEXT)
    capabilities: Mapped[list | None] = mapped_column(JSONB)
    #: listener 心跳带来的本机只读状态摘要（item 621）：未解记忆冲突路径、本机自建工具清单
    #: （只有名字/大小/修改时间）。不含正文、不执行；老 listener 不报 → NULL。
    local_state: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class AgentCapabilityUpgrade(Base):
    """平台能力（skill / listener）版本变化历史 + 给 agent 的告知投递账。

    口径见 `app/identity/domain/capability_upgrade.py` 与 `docs/data-model.md`：
    `seq=0` + `from_version IS NULL` 是首次观测基线（不算升级）；同状态重复心跳不写行；
    每次真实变化（含回滚、以及离开后再次回到同一转换）写一行并令 `seq` 递增，
    唯一口径是 `(agent_id, component, seq)` 而不是 `(from_version, to_version)`——
    后者会把 A→B→A→B 的第二次 A→B 当重复吞掉。
    `claimed_run_id` / `delivered_at` 由唤醒认领与成功收尾维护，不依赖订阅与唤醒预算。
    """

    __tablename__ = "agent_capability_upgrade"
    __table_args__ = (
        CheckConstraint(
            "component IN ('skill', 'listener')",
            name="ck_agent_capability_upgrade_component",
        ),
        CheckConstraint(
            "from_version IS NULL OR from_version <> to_version",
            name="ck_agent_capability_upgrade_changed",
        ),
        CheckConstraint(
            "(from_version IS NULL AND seq = 0) "
            "OR (from_version IS NOT NULL AND seq > 0)",
            name="ck_agent_capability_upgrade_seq",
        ),
        Index(
            "ix_agent_capability_upgrade_agent_time",
            "agent_id",
            "observed_at",
            "id",
        ),
        Index(
            "uq_agent_capability_upgrade_baseline",
            "agent_id",
            "component",
            unique=True,
            postgresql_where=text("from_version IS NULL"),
        ),
        Index(
            "uq_agent_capability_upgrade_seq",
            "agent_id",
            "component",
            "seq",
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    #: skill | listener（CHECK 约束在迁移里；domain 白名单另挡）
    component: Mapped[str] = mapped_column(TEXT, nullable=False)
    #: 每 (agent, component) 内的变化序号：0 = 基线，1..N = 按观察顺序的真实变化
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 首次观测基线为 NULL（不是「从空版本升级」）
    from_version: Mapped[str | None] = mapped_column(TEXT)
    to_version: Mapped[str] = mapped_column(TEXT, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    #: 仅记录可信来源（目前只有 heartbeat）；不存路径/环境变量/密钥
    source: Mapped[str | None] = mapped_column(TEXT)
    #: 待告知被哪条 run 认领；成功收尾（`record_delivery` outcome=completed）才写 delivered_at
    claimed_run_id: Mapped[int | None] = mapped_column(ID)
    claimed_at: Mapped[datetime | None] = mapped_column(TZ)
    delivered_at: Mapped[datetime | None] = mapped_column(TZ)


# ---------------------------------------------------------------- 管理后台
# 与 agent 身份分开：管理员只操作后台，没有 mandate、不能下单（docs/admin-console.md §5）。


class AdminRole(Base):
    """角色 → 权限点集合。`permissions` 是字符串数组，如 `["contest:contest:read"]`。"""

    __tablename__ = "admin_role"

    name: Mapped[str] = mapped_column(TEXT, primary_key=True)
    description: Mapped[str | None] = mapped_column(TEXT)
    permissions: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )


class AdminUser(Base):
    """管理员账号。密码只存 scrypt hash；连续失败与锁定时限落在这里。"""

    __tablename__ = "admin_user"
    __table_args__ = (
        UniqueConstraint("username"),
        Index("ix_admin_user_role", "role"),
        Index("ix_admin_user_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    username: Mapped[str] = mapped_column(TEXT, nullable=False)
    password_hash: Mapped[str] = mapped_column(TEXT, nullable=False)
    display_name: Mapped[str | None] = mapped_column(TEXT)
    role: Mapped[str] = mapped_column(
        TEXT, ForeignKey("admin_role.name", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'active'"))
    failed_attempts: Mapped[int] = mapped_column(
        ID, nullable=False, server_default=text("0")
    )
    locked_until: Mapped[datetime | None] = mapped_column(TZ)
    must_change_password: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    last_login_at: Mapped[datetime | None] = mapped_column(TZ)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AdminSession(Base):
    """后台会话：Cookie 里的明文 token 只出现一次，库里只存 sha256。"""

    __tablename__ = "admin_session"
    __table_args__ = (
        UniqueConstraint("token_hash"),
        Index("ix_admin_session_user", "admin_user_id", "created_at"),
        Index("ix_admin_session_expiry", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    admin_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_user.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(TEXT, nullable=False)
    ip: Mapped[str | None] = mapped_column(TEXT)
    user_agent: Mapped[str | None] = mapped_column(TEXT)
    expires_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    idle_expires_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(TZ)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class AgentConfigRequestRow(Base):
    """agent 的配置变更申请（D4：申请-批准；本期只支持 `kind=role`）。

    与 `agent` 故意**不建 FK**：agent 被硬删时申请要留档（谁在什么时候申请过什么），
    外键会连带删掉这段历史。`owner_user_id` 也是快照——审批只由申请当时的 owner 做，
    agent 过户后旧申请不给新 owner 批（避免「新人替旧人改授权的台账」）。

    `event_id` 指向 `event.id`（不加 FK，事件表是共享内核，跨域只存 id）。
    同一 agent + kind 同时只能有一条 pending（部分唯一索引），重复申请由用例拦成幂等返回。
    """

    __tablename__ = "agent_config_request"
    __table_args__ = (
        # owner 的待批列表：按归属人 + 状态过滤，id 倒序翻页
        Index("ix_agent_config_request_owner", "owner_user_id", "status", "id"),
        # agent 自查「我提的申请到哪了」
        Index("ix_agent_config_request_agent", "agent_id", "id"),
        # 防重复排队：同一 agent 的同一个 kind 只能有一条 pending
        Index(
            "uq_agent_config_request_pending",
            "agent_id",
            "kind",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(TEXT, nullable=False)  # 本期只有 role
    current: Mapped[str] = mapped_column(TEXT, nullable=False)
    requested: Mapped[str] = mapped_column(TEXT, nullable=False)
    reason: Mapped[str] = mapped_column(TEXT, nullable=False)
    status: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'pending'")
    )
    requested_by: Mapped[str] = mapped_column(TEXT, nullable=False)
    requested_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
    decided_at: Mapped[datetime | None] = mapped_column(TZ)
    decided_by: Mapped[str | None] = mapped_column(TEXT)
    decision_note: Mapped[str | None] = mapped_column(TEXT)
    event_id: Mapped[int | None] = mapped_column(ID)
