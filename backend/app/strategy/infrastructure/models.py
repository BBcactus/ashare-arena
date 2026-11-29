"""strategy 域持久化模型：`playbook`（打法模板）与 `role`（授权对象模板）。

口径见 `docs/data-model.md` §9。两张表都**不挂业务外键**：
- `playbook.agent_id` / `role.agent_id` 只记生成者（来源标记，agent 被删后模板仍在）；
- 两者都是**用户私有**资源：`user_id` 记归属用户，同一用户名下所有 agent 都能选用；
  `visibility=public` 时其他登录用户只读可选。`shared` 是旧分享开关，与 visibility 同步。
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, Index, Integer, UniqueConstraint, Uuid, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.infra.columns import ID, TEXT, TZ
from app.shared.infra.db import Base


class PlaybookRow(Base):
    """一套打法模板：`template` 是声明式 JSON，执行逻辑不在代码里写死。"""

    __tablename__ = "playbook"
    __table_args__ = (
        UniqueConstraint("key"),
        Index("ix_playbook_status_source", "status", "source"),
        Index("ix_playbook_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(TEXT, nullable=False)  # daban / custom_xxx / agent_xxx
    name: Mapped[str] = mapped_column(TEXT, nullable=False)  # 中文名：打板 / 接力
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    template: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    description: Mapped[str | None] = mapped_column(TEXT)
    source: Mapped[str] = mapped_column(TEXT, nullable=False)  # preset / user / agent
    agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)  # 生成者 agent（来源标记，不再决定归属）
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)  # 归属用户：同一用户名下 agent 都可选用
    visibility: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'private'")
    )  # private / public
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'active'"))
    #: 旧分享开关，与 visibility 同步：public ⇔ shared=True。
    shared: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class RoleRow(Base):
    """授权对象模板：mandate 是代码可校验的硬约束（`docs/risk-control.md` §二）。"""

    __tablename__ = "role"
    __table_args__ = (
        UniqueConstraint("name"),
        Index("ix_role_status_source", "status", "source"),
        Index("ix_role_agent", "agent_id"),
        Index("ix_role_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(TEXT, nullable=False)  # 稳健打板手 / 趋势跟随
    mandate: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    allowed_playbooks: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    forbidden: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    style: Mapped[str | None] = mapped_column(TEXT)
    horizon: Mapped[str | None] = mapped_column(TEXT)  # 5d / 20d
    brief: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # 5 区块长文本说明（只属于角色）
    tags: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )  # 展示用分类标签：游资 / 基金经理 / 短线…（不参与风控判定）
    preset_subscriptions: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )  # 绑定此角色时带出的预设事件订阅（只是默认值，用户/agent 之后可增删）
    #: 角色类型（item 111 / S2）：trading / research / risk / review。存量行由
    #: 迁移的 server_default 回填成 trading，行为不变。
    kind: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'trading'"))
    #: 能力清单：market.read / account.read / trading.write / strategy.read /
    #: strategy.write，`["*"]` = 全量。MCP tools/list 与下单闸门都读这一列。
    capabilities: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[\"*\"]'::jsonb")
    )
    #: 是否允许开仓；非 trading 类角色恒 false（应用层校验，迁移只回填不动逻辑）。
    trading_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    #: 日预算（token/次数/成本），{} = 不限额；S3 运行档案读它。
    budget: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    #: 怎么跑：单轮超时 / 每日唤醒上限 / 检查点 / 续跑 / 模型覆盖。
    run_profile: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    #: 交付契约：deliverable / format / sections / requires_evidence。
    output_contract: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    source: Mapped[str] = mapped_column(TEXT, nullable=False)  # preset / user / agent
    agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)  # 创建者 agent（来源标记，不再决定归属）
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)  # 归属用户：同一用户名下 agent 都可选用
    visibility: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'private'")
    )  # private / public
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'active'"))
    #: 旧分享开关，与 visibility 同步：public ⇔ shared=True。
    shared: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
