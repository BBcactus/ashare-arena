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
    同一 target 同一时刻至多一条 `enabled` 出站绑定（`ux_channel_binding_active_outbound`），
    并发切换靠这条部分唯一索引兜底，不靠应用层「先查再写」。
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
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
