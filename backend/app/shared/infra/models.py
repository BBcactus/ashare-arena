"""横切表：`audit_log`（审计，append-only）与 `config`（配置中心）。

口径见 `docs/data-model.md` §7、`docs/observability.md`、`docs/config-and-decoupling.md`。
两张表都不带业务外键：审计要能在主体被删后仍然可读，配置中心是跨领域的键值树。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import Index, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.infra.columns import ID, TEXT, TZ
from app.shared.infra.db import Base


class AuditLog(Base):
    """审计流水：只 insert，不 update/delete（`backend/CLAUDE.md` §10）。"""

    __tablename__ = "audit_log"
    __table_args__ = (
        Index("ix_audit_log_subject", "subject_type", "subject_id"),
        Index("ix_audit_log_actor", "actor_type", "actor_id"),
        Index("ix_audit_log_created_at", "created_at"),
        # 「某类操作最近发生了什么」——风控复盘/审计报表的典型查询
        Index("ix_audit_log_action_created", "action", "created_at"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    #: owner / agent / system / admin —— 四个值由 `ck_audit_log_actor_type` 约束。
    actor_type: Mapped[str] = mapped_column(TEXT, nullable=False)
    actor_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    action: Mapped[str] = mapped_column(TEXT, nullable=False)  # place_order/cancel/wake.done...
    subject_type: Mapped[str | None] = mapped_column(TEXT)
    subject_id: Mapped[str | None] = mapped_column(TEXT)
    trace_id: Mapped[str | None] = mapped_column(TEXT)
    #: success / rejected / failed —— 三个值由 `ck_audit_log_result` 约束。
    result: Mapped[str] = mapped_column(TEXT, nullable=False)
    detail: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    # 客户端指纹：只有 HTTP 请求产生的审计才有；定时任务/事件重放为 NULL（历史行也为 NULL）。
    # 不建索引——不按 IP 检索，真要查走 `detail` 或时间窗。
    client_ip: Mapped[str | None] = mapped_column(TEXT)
    user_agent: Mapped[str | None] = mapped_column(TEXT)


class ConfigEntry(Base):
    """配置中心：比赛参数、风控阈值等「数据不是代码」的可调项。"""

    __tablename__ = "config"
    __table_args__ = (UniqueConstraint("key", "scope"),)

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(TEXT, nullable=False)  # contest.3.entry_fee
    scope: Mapped[str] = mapped_column(TEXT, nullable=False)  # agent/role/env/global
    value: Mapped[dict | list | str | int | float | bool | None] = mapped_column(JSONB)
    value_type: Mapped[str | None] = mapped_column(TEXT)
    description: Mapped[str | None] = mapped_column(TEXT)
    updated_by: Mapped[str | None] = mapped_column(TEXT)
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
