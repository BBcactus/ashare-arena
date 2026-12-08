"""`notification` 表（`docs/data-model.md` §notification）。

只做行 ↔ 领域对象搬运；跨域引用（`recipient_user_id` / `event_id`）**不建外键**，
跟 `wake_queue.agent_id` 一致——拆域、迁数据时不用先解约束，清理靠应用层。
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BOOLEAN, Index, UniqueConstraint, Uuid, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.infra.columns import ID, SMALLINT, TEXT, TZ
from app.shared.infra.db import Base


class NotificationRow(Base):
    """一条站内信。severity：0=P0 / 1=P1 / 2=P2（与 `shared.events` 的 `Severity` 同源）。"""

    __tablename__ = "notification"
    __table_args__ = (
        # 收件箱唯一定位路径：某人的通知按 id 倒序，未读过滤共用这棵索引
        Index("ix_notification_recipient_read", "recipient_user_id", "read_at", "id"),
        Index("ix_notification_created", "created_at"),
        # 部分唯一：没 dedupe_key 的行（人工补发 / 系统提示）不参与唯一性
        Index(
            "ix_notification_dedupe",
            "recipient_user_id",
            "dedupe_key",
            unique=True,
            postgresql_where=text("dedupe_key IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    recipient_user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(TEXT, nullable=False)
    severity: Mapped[int] = mapped_column(SMALLINT, nullable=False)
    channel: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'inbox'")
    )
    title: Mapped[str] = mapped_column(TEXT, nullable=False)
    body: Mapped[str] = mapped_column(TEXT, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    event_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    dedupe_key: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )


class ChannelBindingRow(Base):
    """外部 IM 会话 ↔ 平台目标（agent / room / user）的绑定（设计 §4.6）。

    `external_id` 是飞书 `chat_id`（`external_type=chat`）或 `open_id`（`user`）；
    `target_id` 存文本（agent UUID / room 自增 id / user UUID），跨域不建外键。
    同一 target 同一时刻至多一条 `enabled` 出站绑定（`ux_channel_binding_active_outbound`）；
    同一外部会话同一时刻至多一条 `enabled` 入站绑定（`ux_channel_binding_active_inbound`）。
    并发切换靠这两条部分唯一索引兜底，不靠应用层「先查再写」。
    """

    __tablename__ = "channel_binding"
    __table_args__ = (
        UniqueConstraint(
            "channel",
            "external_type",
            "external_id",
            "target_kind",
            "target_id",
            name="uq_channel_binding_target",
        ),
        Index("ix_channel_binding_owner", "owner_user_id"),
        Index(
            "ix_channel_binding_external",
            "channel",
            "external_type",
            "external_id",
        ),
        # 管理端按目标反查绑定
        Index(
            "ix_channel_binding_channel_target",
            "channel",
            "target_kind",
            "target_id",
        ),
        # 部分唯一：同一外部会话至多一条启用中的入站绑定，与 outbound 条对称
        Index(
            "ux_channel_binding_active_inbound",
            "channel",
            "external_type",
            "external_id",
            unique=True,
            postgresql_where=text("enabled AND direction IN ('inbound', 'both')"),
        ),
        Index(
            "ux_channel_binding_active_outbound",
            "target_kind",
            "target_id",
            unique=True,
            postgresql_where=text("enabled AND direction IN ('outbound', 'both')"),
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    channel: Mapped[str] = mapped_column(TEXT, nullable=False)
    external_type: Mapped[str] = mapped_column(TEXT, nullable=False)
    external_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    external_name: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    target_kind: Mapped[str] = mapped_column(TEXT, nullable=False)
    target_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    direction: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'both'")
    )
    reply_mode: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'mirror'")
    )
    notify: Mapped[bool] = mapped_column(
        BOOLEAN, nullable=False, server_default=text("false")
    )
    enabled: Mapped[bool] = mapped_column(
        BOOLEAN, nullable=False, server_default=text("true")
    )
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    #: 谁建的（`admin:{username}` / `owner:{user_id}`）；空串 = 迁移前的历史行
    created_by: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("''")
    )
    #: 来源：manual（页面配置）/ code（配对码）/ inbound（入站自动建）
    source: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'manual'")
    )
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )


class ChannelIdentityRow(Base):
    """飞书用户（open_id）↔ 平台 `user_account` 的映射（设计 §4.6）。

    `trusted=true` 表示允许以 FULL 权限发指令（Phase 1 只有 owner 为 true）：
    `feishu:` 前缀进 `access_for_origin` 的 FULL 白名单，就是靠这一列为真的前置条件。
    """

    __tablename__ = "channel_identity"
    __table_args__ = (
        UniqueConstraint(
            "channel", "external_user_id", name="uq_channel_identity_external"
        ),
        Index("ix_channel_identity_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(TEXT, nullable=False)
    external_user_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    display_name: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    trusted: Mapped[bool] = mapped_column(
        BOOLEAN, nullable=False, server_default=text("false")
    )
    #: 来源：manual / code；迁移前的历史行一律 manual
    source: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'manual'")
    )
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )


class ChannelAppRow(Base):
    """平台在某 IM 上的应用级凭据（`channel_app`，设计 §3.1）。

    B 口径下这是凭据的**主存储**：admin 页面写入、Fernet 密文（`v1:` 前缀）落库，
    `resolve()` 先读本表、没有该 provider 的行才回落到 `.env`。密文列一律 `*_enc`，
    明文只在进程内解密使用，不回显、不落日志、不进审计。

    `provider` 直接做主键（一行一个 provider）：凭据字段按 provider 固定，不需要
    再做 key/value 表。
    """

    __tablename__ = "channel_app"

    provider: Mapped[str] = mapped_column(TEXT, primary_key=True)
    app_id: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    #: 企微自建应用的 AgentId（飞书不用；留空）
    agent_id: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("''")
    )
    secret_enc: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("''")
    )
    verification_token_enc: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("''")
    )
    encrypt_key_enc: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("''")
    )
    encoding_aes_key_enc: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("''")
    )
    token_enc: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("''")
    )
    enabled: Mapped[bool] = mapped_column(
        BOOLEAN, nullable=False, server_default=text("true")
    )
    #: 回调地址覆盖（留空 = 用 `{public_base}{provider_spec.callback_path}`）
    callback_override: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("''")
    )
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    #: `admin:{username}`；写库的人，审计之外的冗余便于列表展示
    updated_by: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("''")
    )
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )


class ChannelLinkCodeRow(Base):
    """一次性配对码（`channel_link_code`，设计 §3.2）。

    码本身是 bearer secret：只在创建响应里明文返回一次，库里存明文码（要按码查行），
    但不进日志、不进列表、不进审计 detail。`consumed_at` 非空即已用；
    过期与已用都靠服务端判，不靠前端倒计时。
    """

    __tablename__ = "channel_link_code"
    __table_args__ = (
        Index("ix_channel_link_code_provider_expires", "provider", "expires_at"),
        Index("ix_channel_link_code_user_created", "user_id", "created_at"),
    )

    code: Mapped[str] = mapped_column(TEXT, primary_key=True)
    provider: Mapped[str] = mapped_column(TEXT, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    target_kind: Mapped[str] = mapped_column(TEXT, nullable=False)
    target_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    external_type: Mapped[str] = mapped_column(TEXT, nullable=False)
    #: 兑换后生成的绑定行；未兑换为空
    binding_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
