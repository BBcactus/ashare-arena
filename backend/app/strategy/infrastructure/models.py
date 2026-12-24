"""strategy 域持久化模型：`playbook`（打法模板）与 `role`（授权对象模板）。

口径见 `docs/data-model.md` §9。两张表都**不挂业务外键**：
- `playbook.agent_id` / `role.agent_id` 只记生成者（来源标记，agent 被删后模板仍在）；
- 两者都是**用户私有**资源：`user_id` 记归属用户，同一用户名下所有 agent 都能选用；
  `visibility=public` 时其他登录用户只读可选。`shared` 是旧分享开关，与 visibility 同步。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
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
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid
    )  # 生成者 agent（来源标记，不再决定归属）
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


class PlaybookVersionRow(Base):
    """打法版本快照（只追加、不原地覆盖）：旧版保留可追溯，`docs/trade-journal.md` §二。

    `(playbook_key, version)` 唯一；playbook 表仍是「当前版本」。
    """

    __tablename__ = "playbook_version"
    __table_args__ = (
        UniqueConstraint("playbook_key", "version", name="uq_playbook_version_key_version"),
        Index("ix_playbook_version_playbook_key", "playbook_key"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    playbook_key: Mapped[str] = mapped_column(TEXT, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
    template: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    description: Mapped[str | None] = mapped_column(TEXT)
    #: 为什么改成这一版（用户/agent 填）；历史回填的基线与接口缺省时为空。
    change_reason: Mapped[str | None] = mapped_column(TEXT)
    effective_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    created_by: Mapped[str | None] = mapped_column(TEXT)  # 写入者标记（user/agent/admin id）
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class TradeJournalRow(Base):
    """结构化交易日志：**决策当时视角**（不含事后归因，见 `TradeJournalReviewRow`）。"""

    __tablename__ = "trade_journal"
    __table_args__ = (
        Index("ix_trade_journal_agent_id", "agent_id"),
        Index("ix_trade_journal_order_id", "order_id"),
        Index("ix_trade_journal_code", "code"),
        Index("ix_trade_journal_playbook_key", "playbook_key"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    account_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    decision: Mapped[str] = mapped_column(TEXT, nullable=False)  # buy/sell/hold/watch
    code: Mapped[str | None] = mapped_column(TEXT)
    name: Mapped[str | None] = mapped_column(TEXT)
    sector: Mapped[str | None] = mapped_column(TEXT)
    playbook_key: Mapped[str | None] = mapped_column(TEXT)
    playbook_version: Mapped[int | None] = mapped_column(Integer)
    setup: Mapped[str | None] = mapped_column(TEXT)
    reason: Mapped[str] = mapped_column(TEXT, nullable=False)
    hypothesis: Mapped[str | None] = mapped_column(TEXT)
    invalidation: Mapped[str | None] = mapped_column(TEXT)
    plan_position_pct: Mapped[float | None] = mapped_column(Numeric(6, 2))
    risk_points: Mapped[str | None] = mapped_column(TEXT)
    #: 市场特征快照（JSONB）：缺失显式 `{"status": "unknown"}`，不编造不当 0。
    market_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text('\'{"status": "unknown"}\'::jsonb')
    )
    decision_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    order_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class TradeJournalReviewRow(Base):
    """事后复盘：结论/错误类型/教训标签 + 服务端计算的反事实快照（事后视角）。"""

    __tablename__ = "trade_journal_review"
    __table_args__ = (
        UniqueConstraint("journal_id", name="uq_trade_journal_review_journal_id"),
        Index("ix_trade_journal_review_agent_id", "agent_id"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    journal_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("trade_journal.id", ondelete="CASCADE"), nullable=False
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    verdict: Mapped[str] = mapped_column(TEXT, nullable=False)  # right/wrong/mixed/unknown
    error_type: Mapped[str | None] = mapped_column(TEXT)
    lessons: Mapped[str | None] = mapped_column(TEXT)
    tags: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    notes: Mapped[str | None] = mapped_column(TEXT)
    horizon_days: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("5"))
    counterfactual: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    reviewed_by: Mapped[str | None] = mapped_column(TEXT)
    reviewed_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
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
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid
    )  # 创建者 agent（来源标记，不再决定归属）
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


class TrialBudgetRow(Base):
    """策略试验风险预算（item 635，`docs/trial-budget.md`）。

    挂在现有模拟 `capital_account` + 打法版本上的一组上限/状态；**不是资金池**，
    不碰本金分配、冻结与账本。按 account 唯一幂等键（可空，NULL 不参与）。
    """

    __tablename__ = "trial_budget"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "idempotency_key", name="uq_trial_budget_account_idem"
        ),
        Index("ix_trial_budget_account_id", "account_id"),
        Index("ix_trial_budget_agent_id", "agent_id"),
        Index(
            "ix_trial_budget_account_status_key",
            "account_id",
            "status",
            "playbook_key",
        ),
        Index("ix_trial_budget_playbook_key", "playbook_key"),
        CheckConstraint(
            "status IN ('active', 'paused', 'exhausted', 'expired', 'retired')",
            name="status_valid",
        ),
        CheckConstraint("baseline_equity >= 0", name="baseline_non_negative"),
        CheckConstraint(
            "max_loss_per_trade IS NULL OR max_loss_per_trade > 0",
            name="max_loss_per_trade_positive",
        ),
        CheckConstraint(
            "max_daily_loss IS NULL OR max_daily_loss > 0",
            name="max_daily_loss_positive",
        ),
        CheckConstraint(
            "max_cumulative_loss IS NULL OR max_cumulative_loss > 0",
            name="max_cumulative_loss_positive",
        ),
        CheckConstraint(
            "max_drawdown_pct IS NULL OR (max_drawdown_pct > 0 AND max_drawdown_pct <= 1)",
            name="max_drawdown_pct_range",
        ),
        CheckConstraint(
            "max_position_pct IS NULL OR (max_position_pct > 0 AND max_position_pct <= 1)",
            name="max_position_pct_range",
        ),
        CheckConstraint(
            "max_trades_total IS NULL OR max_trades_total >= 1",
            name="max_trades_total_positive",
        ),
        CheckConstraint(
            "max_trades_per_day IS NULL OR max_trades_per_day >= 1",
            name="max_trades_per_day_positive",
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    account_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    playbook_key: Mapped[str] = mapped_column(TEXT, nullable=False)
    playbook_version: Mapped[int | None] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
    status: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'active'")
    )
    baseline_equity: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    baseline_as_of: Mapped[datetime] = mapped_column(TZ, nullable=False)
    max_loss_per_trade: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    max_daily_loss: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    max_cumulative_loss: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    max_drawdown_pct: Mapped[Decimal | None] = mapped_column(Numeric(7, 4))
    max_position_pct: Mapped[Decimal | None] = mapped_column(Numeric(7, 4))
    max_trades_total: Mapped[int | None] = mapped_column(Integer)
    max_trades_per_day: Mapped[int | None] = mapped_column(Integer)
    deadline_at: Mapped[datetime | None] = mapped_column(TZ)
    status_reason: Mapped[str | None] = mapped_column(TEXT)
    trigger_evidence: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    status_changed_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
    idempotency_key: Mapped[str | None] = mapped_column(TEXT)
    created_by_type: Mapped[str] = mapped_column(TEXT, nullable=False)
    created_by_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class TrialBudgetEventRow(Base):
    """预算状态迁移 append-only 轨迹；终态事件部分唯一防重放重复停用。"""

    __tablename__ = "trial_budget_event"
    __table_args__ = (
        Index("ix_trial_budget_event_budget_created", "budget_id", "created_at"),
        CheckConstraint(
            "event_type IN ('created', 'updated', 'paused', 'resumed', 'retired', "
            "'exhausted', 'expired')",
            name="event_type_valid",
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    budget_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("trial_budget.id", ondelete="CASCADE"), nullable=False
    )
    event_type: Mapped[str] = mapped_column(TEXT, nullable=False)
    from_status: Mapped[str | None] = mapped_column(TEXT)
    to_status: Mapped[str] = mapped_column(TEXT, nullable=False)
    reason_code: Mapped[str | None] = mapped_column(TEXT)
    reason: Mapped[str | None] = mapped_column(TEXT)
    evidence: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    as_of: Mapped[datetime] = mapped_column(TZ, nullable=False)
    actor_type: Mapped[str] = mapped_column(TEXT, nullable=False)
    actor_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    trace_id: Mapped[str | None] = mapped_column(TEXT)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )


class TrialBudgetTradeRow(Base):
    """试验成交归属分片（item 635，append-only）。

    一笔真实 `oms_trade` 可按归属规则分给 1..N 笔试验预算（显式归属买入/卖出，
    或未归属卖出按账户+代码对试验未平仓分片）。`realized_pnl` 为该预算自身的
    移动平均成本口径已实现盈亏（含买入分摊费用进成本、卖出费用进损益）。
    同一 `(trade_id, budget_id)` 唯一：重复事件/重启/重放不会重复扣预算。
    """

    __tablename__ = "trial_budget_trade"
    __table_args__ = (
        UniqueConstraint(
            "trade_id", "budget_id", name="uq_trial_budget_trade_trade_budget"
        ),
        Index("ix_trial_budget_trade_budget_traded", "budget_id", "traded_at", "id"),
        Index("ix_trial_budget_trade_account_code", "account_id", "code", "traded_at"),
        Index("ix_trial_budget_trade_trade_id", "trade_id"),
        CheckConstraint("side IN ('buy', 'sell')", name="side_valid"),
        CheckConstraint("qty > 0", name="qty_positive"),
        CheckConstraint("price >= 0 AND amount >= 0 AND fee >= 0", name="amounts_non_negative"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    budget_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("trial_budget.id", ondelete="CASCADE"), nullable=False
    )
    account_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    trade_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    order_id: Mapped[int | None] = mapped_column(BigInteger)
    code: Mapped[str] = mapped_column(TEXT, nullable=False)
    side: Mapped[str] = mapped_column(TEXT, nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    fee: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    cost_basis_removed: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, server_default=text("0"), default=Decimal("0.00")
    )
    realized_pnl: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, server_default=text("0"), default=Decimal("0.00")
    )
    traded_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )


#: 规则版本状态（与 `strategy.domain.rule_state.STATUSES` 一致）。
_RULE_STATUS_SQL = (
    "('draft', 'validated', 'replay_checked', 'shadow', 'active', "
    "'paused', 'standby', 'auto_stopped', 'retired')"
)


class StrategyRuleRow(Base):
    """策略规则聚合根（item 637 S1）：稳定身份 + 当前版本状态镜像。"""

    __tablename__ = "strategy_rule"
    __table_args__ = (
        UniqueConstraint("rule_key", name="uq_strategy_rule_rule_key"),
        Index("ix_strategy_rule_account_status", "account_id", "status"),
        Index("ix_strategy_rule_agent_id", "agent_id"),
        Index("ix_strategy_rule_user_id", "user_id"),
        CheckConstraint(
            r"rule_key ~ '^[a-z0-9][a-z0-9_-]{2,39}$'",
            name="ck_strategy_rule_rule_key_format",
        ),
        CheckConstraint(
            "created_by_type IN ('owner', 'agent')",
            name="ck_strategy_rule_created_by_type",
        ),
        CheckConstraint(
            f"status IN {_RULE_STATUS_SQL}",
            name="ck_strategy_rule_status",
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    rule_key: Mapped[str] = mapped_column(TEXT, nullable=False)
    name: Mapped[str] = mapped_column(TEXT, nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by_type: Mapped[str] = mapped_column(TEXT, nullable=False)
    created_by_actor_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    current_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1"), default=1
    )
    status: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'draft'"), default="draft"
    )
    retired_at: Mapped[datetime | None] = mapped_column(TZ)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )


class StrategyRuleVersionRow(Base):
    """策略规则不可变版本（item 637 S1）：spec 与生命周期状态唯一事实。

    `spec` 仅在 `draft` 可改；`validated` 起不可改，改配置 = 新版本。
    """

    __tablename__ = "strategy_rule_version"
    __table_args__ = (
        UniqueConstraint("rule_id", "version", name="uq_strategy_rule_version"),
        Index("ix_strategy_rule_version_status", "status"),
        Index("ix_strategy_rule_version_trial_budget_id", "trial_budget_id"),
        CheckConstraint("version >= 1", name="ck_strategy_rule_version_positive"),
        CheckConstraint(
            f"status IN {_RULE_STATUS_SQL}",
            name="ck_strategy_rule_version_status",
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    rule_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("strategy_rule.id", ondelete="CASCADE"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'draft'"), default="draft"
    )
    spec: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    spec_hash: Mapped[str | None] = mapped_column(TEXT)
    validate_report: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    replay_gate_id: Mapped[int | None] = mapped_column(BigInteger)
    trial_budget_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("trial_budget.id", ondelete="SET NULL")
    )
    playbook_key: Mapped[str | None] = mapped_column(TEXT)
    playbook_version: Mapped[int | None] = mapped_column(Integer)
    auto_stop_reason: Mapped[str | None] = mapped_column(TEXT)
    auto_stop_detail: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    validated_at: Mapped[datetime | None] = mapped_column(TZ)
    activated_at: Mapped[datetime | None] = mapped_column(TZ)
    paused_at: Mapped[datetime | None] = mapped_column(TZ)
    auto_stopped_at: Mapped[datetime | None] = mapped_column(TZ)
    retired_at: Mapped[datetime | None] = mapped_column(TZ)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )


class StrategyAccountSwitchRow(Base):
    """账户级策略开关（item 637 S1）：账户止血，不改版本状态；owner/admin 可写。"""

    __tablename__ = "strategy_account_switch"
    __table_args__ = (
        CheckConstraint(
            "by_type IN ('owner', 'admin')",
            name="ck_strategy_account_switch_by_type",
        ),
    )

    account_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    reason: Mapped[str | None] = mapped_column(TEXT)
    by_type: Mapped[str] = mapped_column(TEXT, nullable=False)
    by_actor_id: Mapped[str] = mapped_column(TEXT, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
