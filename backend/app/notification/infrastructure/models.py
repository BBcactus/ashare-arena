"""`notification` 表（`docs/data-model.md` §notification）。

只做行 ↔ 领域对象搬运；跨域引用（`recipient_user_id` / `event_id`）**不建外键**，
跟 `wake_queue.agent_id` 一致——拆域、迁数据时不用先解约束，清理靠应用层。
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Index, Uuid, func, text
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
