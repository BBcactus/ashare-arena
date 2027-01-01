"""交易 ORM 模型（`docs/data-model.md` §5）。

六张表：资金账户 / 委托 / 成交 / 持仓 / 资金流水 / T+1 解锁记录。
- `capital_account` 资金三态：`cash`（总额）/ `frozen_cash`（挂单冻结）/ `withdrawable_cash`（预留）
- `oms_order` 有 submitted/partial/filled/cancelled/expired 五态，**没有 rejected**：拒单在前置检查，
  不入委托队列（否则 agent 会把废单当"已受理"反复重试）
- `oms_position.frozen_qty` 是挂单卖出的冻结，`qty_available` 是 T+1 解锁后的可卖量
"""
from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.infra.columns import AMOUNT, ID, PRICE, TEXT, TZ
from app.shared.infra.db import Base


class CapitalAccount(Base):
    __tablename__ = "capital_account"
    __table_args__ = (
        Index(
            "uq_capital_account_contest_agent",
            "contest_id",
            "owner_agent_id",
            unique=True,
            postgresql_where=text("contest_id IS NOT NULL"),
            sqlite_where=text("contest_id IS NOT NULL"),
        ),
        Index("ix_capital_account_contest", "contest_id"),
        Index("ix_capital_account_principal", "principal_id"),
        Index("ix_capital_account_principal_archived", "principal_id", "archived_at"),
        # 数活跃个人账户用（最多 5 个的判断），迁移 `20261201_capital_pool` 建的部分索引。
        Index(
            "ix_capital_account_personal_active",
            "principal_id",
            postgresql_where=text("archived_at IS NULL AND source = 'personal'"),
        ),
        # 库内 CHECK（数据一致性 P2-6，迁移 `20261297_trading_checks`）：现金/冻结
        # 非负。约束名由命名约定补成 `ck_capital_account_<name>`。
        # **不落** `frozen_cash <= cash` 与 `withdrawable_cash >= 0`：满仓买单部分成交时
        # 首笔最低佣金（一次性计入）与 est_fee 等比解冻之差会产生 `frozen_cash > cash`、
        # 负 `withdrawable_cash` 的合法中间态（docs/data-model.md §12.2）。可取现金只做
        # 对账观察（reconcile `withdrawable_vs_cash`），不落 CHECK。
        CheckConstraint("cash >= 0", name="cash_non_negative"),
        CheckConstraint("frozen_cash >= 0", name="frozen_cash_non_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    creation_order: Mapped[int] = mapped_column(BigInteger, Identity(), unique=True)
    principal_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    # 账户显示名：列表与详情页要靠它认账户（历史行由迁移回填「账户 #id」）
    name: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    currency: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'CNY'"))
    initial_capital: Mapped[Decimal] = mapped_column(
        AMOUNT, nullable=False, server_default=text("1000000.00")
    )
    cash: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False, server_default=text("0.00"))
    frozen_cash: Mapped[Decimal] = mapped_column(
        AMOUNT, nullable=False, server_default=text("0.00")
    )
    withdrawable_cash: Mapped[Decimal] = mapped_column(
        AMOUNT, nullable=False, server_default=text("0.00")
    )
    source: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'personal'"))
    # 当日基准权益（mandate 单日亏损口径，`docs/risk-control.md` §三）；历史行可为 NULL
    day_start_equity: Mapped[Decimal | None] = mapped_column(AMOUNT, nullable=True)
    day_start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # 归档：有交易记录的账户不删只归档，归档后不参与下单解析与汇总
    archived_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    # 比赛账户归属：contest_id 非空 = 比赛专用账户（与个人账户硬隔离）
    contest_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    owner_agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    # 账户级主打法（D2）：NULL = 回退 agent 主打法。只存 id 不建 FK
    # （与 `agent.playbook_id` 同口径）；索引见迁移 `20261255_account_playbook`。
    playbook_id: Mapped[int | None] = mapped_column(ID, nullable=True)
    # 账户级交易规则（item 275，`docs/design/account-level-config.md` §2.2）。
    # 设计稿写明 numeric(6,4)（不是 shared 的 PCT=Numeric(5,4)）：留两位整数位，
    # 栏杆"总仓 1.5 倍"之类的显式杠杆配置不用改类型。
    max_position_pct: Mapped[Decimal] = mapped_column(
        Numeric(6, 4), nullable=False, server_default=text("0.20")
    )
    max_gross_pct: Mapped[Decimal] = mapped_column(
        Numeric(6, 4), nullable=False, server_default=text("1.00")
    )
    max_daily_loss_pct: Mapped[Decimal] = mapped_column(
        Numeric(6, 4), nullable=False, server_default=text("0.03")
    )
    max_trades_per_day: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("5")
    )
    # 允许买入的板块：`{main}` 起步（fail-closed），`{main,gem,star,bse}` = 全板块
    allowed_boards: Mapped[list[str]] = mapped_column(
        ARRAY(TEXT), nullable=False, server_default=text("'{main}'::text[]")
    )
    # 允许使用的打法 slug；空数组 = 不限
    allowed_playbooks: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    # 账户级禁买名单（板块/概念/个股），与 `Playbook.forbidden` 同口径
    forbidden: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class OmsOrder(Base):
    __tablename__ = "oms_order"
    __table_args__ = (
        UniqueConstraint("idempotency_key"),
        Index("ix_oms_order_account_submitted", "account_id", "submitted_at"),
        Index("ix_oms_order_status_submitted", "status", "submitted_at"),
        Index("ix_oms_order_code", "code"),
        # 删 agent / 删号清库按 `agent_id` 盘点历史与在途；没有索引时是全表扫，
        # 而 `DeleteAgent` 正持 agent 行锁，锁持有时间会随历史行数线性恶化
        # （迁移 `20261293_identity_purge_indexes`）。
        Index("ix_oms_order_agent_id", "agent_id"),
        # 执行链（§4.2）：matcher 排序索引 + 子单回指触发单
        Index("ix_oms_order_queue_order", "status", "priority", "submitted_at", "id"),
        Index("ix_oms_order_parent_trigger", "parent_trigger_id"),
        Index("ix_oms_order_trial_budget_id", "trial_budget_id"),
        Index(
            "ix_oms_order_account_trial_status",
            "account_id",
            "trial_budget_id",
            "status",
        ),
        # 策略模拟盘执行归属（item 641 S3）：按版本查在途买单、按账户+版本查单。
        Index("ix_oms_order_strategy_version_id", "strategy_version_id"),
        Index(
            "ix_oms_order_strategy_account_status",
            "account_id",
            "strategy_version_id",
            "status",
        ),
        # 开盘竞价待结算单：09:25 结算与 09:30 兜底清理都按这个部分索引扫。
        # 索引列对齐库（迁移 20261279 建的是 `(submitted_at) WHERE auction_pending`）：
        # 查询按 `submitted_at` 区间过滤并按其排序，布尔列本身做索引列没有选择性；
        # 库是部署事实，模型跟库走，不为索引重建写迁移。
        Index(
            "ix_oms_order_auction_pending",
            "submitted_at",
            postgresql_where=text("auction_pending"),
        ),
        # 库内 CHECK（数据一致性 P2-6，迁移 `20261297_trading_checks`）。
        # `auction_pending ⇒ status 在途` 不在这里：PR #309 评审 P3-6 已决定不加
        # DB CHECK（见 docs/data-model.md §oms_order）。
        CheckConstraint("qty > 0", name="qty_positive"),
        CheckConstraint("price > 0", name="price_positive"),
        CheckConstraint("filled_qty >= 0", name="filled_qty_non_negative"),
        CheckConstraint("filled_qty <= qty", name="filled_qty_within_qty"),
        CheckConstraint("filled_amount >= 0", name="filled_amount_non_negative"),
        CheckConstraint("est_fee >= 0", name="est_fee_non_negative"),
        CheckConstraint("side IN ('buy', 'sell')", name="side_valid"),
        CheckConstraint(
            "status IN ('submitted', 'partial', 'filled', 'cancelled', 'expired')",
            name="status_valid",
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("capital_account.id"), nullable=False
    )
    agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    code: Mapped[str] = mapped_column(TEXT, nullable=False)
    side: Mapped[str] = mapped_column(TEXT, nullable=False)  # buy / sell
    price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)  # 限价（拦截线）
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    filled_qty: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    filled_amount: Mapped[Decimal] = mapped_column(
        AMOUNT, nullable=False, server_default=text("0.00")
    )
    # 下单时按限价预估的费用（含最低佣金），成交/撤单按它解冻
    est_fee: Mapped[Decimal] = mapped_column(
        AMOUNT, nullable=False, server_default=text("0.00")
    )
    status: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'submitted'")
    )
    reason: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    idempotency_key: Mapped[str | None] = mapped_column(TEXT)
    submitted_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    filled_at: Mapped[datetime | None] = mapped_column(TZ)
    cancelled_at: Mapped[datetime | None] = mapped_column(TZ)
    expired_at: Mapped[datetime | None] = mapped_column(TZ)
    # 贴板排队状态（item 209）：与成交同事务落库，跨撮合轮次延续。
    # `queue_ahead IS NULL` = 不在队列；累计成交量可能超过 INT，用 BIGINT。
    queue_ahead: Mapped[int | None] = mapped_column(Integer)
    queued_at: Mapped[datetime | None] = mapped_column(TZ)
    queue_ref_volume: Mapped[int | None] = mapped_column(BigInteger)
    queue_ref_seal: Mapped[int | None] = mapped_column(Integer)
    # 最近一次撮合跳过原因（roadmap #17）：原因码与 `docs/trading-engine.md` §八
    # gap 全表同口径，空值 = 没在跳过；数据可用的轮次刷新/清空，终态由
    # `Order.enter_terminal` 清空。
    last_match_skip: Mapped[str | None] = mapped_column(TEXT)
    last_match_at: Mapped[datetime | None] = mapped_column(TZ)
    # 执行链增量（docs/design/execution-chain.md §4.2）：历史行由迁移回填。
    origin: Mapped[str | None] = mapped_column(
        TEXT, server_default=text("'agent'")
    )  # agent|risk_trigger|conditional|replace|admin|liquidation
    parent_trigger_id: Mapped[int | None] = mapped_column(BigInteger)
    replaces_order_id: Mapped[int | None] = mapped_column(BigInteger)
    replaced_by_order_id: Mapped[int | None] = mapped_column(BigInteger)
    priority: Mapped[int | None] = mapped_column(Integer, server_default=text("100"))
    # 开盘集合竞价挂单：09:15–09:30 下单为 true，09:25 结算未成交 / 09:30 兜底后置
    # false。不变式：`true ⇒ status 在途`——终态转换经 `Order.enter_terminal` 一并
    # 清零（Orca 跟踪项 107），历史污染行由迁移 `20261287_auction_pending_fix` 回填。
    auction_pending: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    # 试验归属（item 635）：只为现有下单/风控/撮合链路提供口径，不建外键、不改资金。
    trial_budget_id: Mapped[int | None] = mapped_column(BigInteger)
    playbook_key: Mapped[str | None] = mapped_column(TEXT)
    playbook_version: Mapped[int | None] = mapped_column(Integer)
    # 策略模拟盘归属（item 641 S3，设计 §8.4）：只做归因/守卫/自动停用撤单，
    # 不建外键、不改既有交易约束与资金模型；SELL 含 OCO 子单继承同版本。
    strategy_rule_id: Mapped[int | None] = mapped_column(BigInteger)
    strategy_version_id: Mapped[int | None] = mapped_column(BigInteger)
    strategy_signal_id: Mapped[int | None] = mapped_column(BigInteger)


class OmsOrderTrigger(Base):
    """触发单（保护 / 条件单的意图，`docs/design/execution-chain.md` §4.1）。

    独立于 `oms_order`：未触发的意图不是委托；真正下出的子单才进订单表，
    由 `child_order_id` 回指。本片只建表与 CRUD，不实现触发引擎。
    """

    __tablename__ = "oms_order_trigger"
    __table_args__ = (
        UniqueConstraint(
            "child_idempotency_key", name="uq_oms_order_trigger_child_idem"
        ),
        Index("ix_oms_order_trigger_account_status", "account_id", "status"),
        Index("ix_oms_order_trigger_status_valid_until", "status", "valid_until"),
        Index("ix_oms_order_trigger_code_status", "code", "status"),
        Index("ix_oms_order_trigger_oco_group", "oco_group"),
        Index("ix_oms_order_trigger_child_order", "child_order_id"),
        Index("ix_oms_order_trigger_parent_order", "parent_order_id"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("capital_account.id"), nullable=False
    )
    agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    code: Mapped[str] = mapped_column(TEXT, nullable=False)
    side: Mapped[str] = mapped_column(TEXT, nullable=False)  # sell / buy|sell
    kind: Mapped[str] = mapped_column(TEXT, nullable=False)
    status: Mapped[str] = mapped_column(TEXT, nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    reserved_qty: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    trigger_spec: Mapped[dict] = mapped_column(JSONB, nullable=False)
    action_spec: Mapped[dict] = mapped_column(JSONB, nullable=False)
    oco_group: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    oco_role: Mapped[str | None] = mapped_column(TEXT)  # stop | profit
    parent_order_id: Mapped[int | None] = mapped_column(BigInteger)
    child_order_id: Mapped[int | None] = mapped_column(BigInteger)
    child_idempotency_key: Mapped[str | None] = mapped_column(TEXT)
    fire_seq: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    last_observed_price: Mapped[Decimal | None] = mapped_column(PRICE)
    last_seal_volume: Mapped[int | None] = mapped_column(BigInteger)
    last_quote_as_of: Mapped[datetime | None] = mapped_column(TZ)
    # 事故复盘口径（2026-12-04 串号）：上一轮用的是谁的、谁给的行情 + 昨收锚点
    last_quote_code: Mapped[str | None] = mapped_column(TEXT)
    last_quote_source: Mapped[str | None] = mapped_column(TEXT)
    last_quote_prev_close: Mapped[Decimal | None] = mapped_column(PRICE)
    armed_at: Mapped[datetime | None] = mapped_column(TZ)
    triggered_at: Mapped[datetime | None] = mapped_column(TZ)
    firing_since: Mapped[datetime | None] = mapped_column(TZ)
    valid_until: Mapped[datetime | None] = mapped_column(TZ)
    expires_reason: Mapped[str | None] = mapped_column(TEXT)
    last_block_reason: Mapped[str | None] = mapped_column(TEXT)
    last_block_at: Mapped[datetime | None] = mapped_column(TZ)
    retry_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    reason: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    trace_id: Mapped[str | None] = mapped_column(TEXT)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class OmsOrderReject(Base):
    """被拒的下单尝试（append-only，`docs/design/execution-chain.md` §4.3）。

    给 agent 的业务回执；owner 的不可变审计仍在 `audit_log`。只 insert，不 update/delete。
    """

    __tablename__ = "oms_order_reject"
    __table_args__ = (
        Index("ix_oms_order_reject_account_created", "account_id", text("created_at DESC")),
        Index("ix_oms_order_reject_agent_created", "agent_id", text("created_at DESC")),
        Index(
            "ix_oms_order_reject_reason_created", "reason_code", text("created_at DESC")
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    account_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    code: Mapped[str] = mapped_column(TEXT, nullable=False)
    side: Mapped[str] = mapped_column(TEXT, nullable=False)
    price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    reason_code: Mapped[str] = mapped_column(TEXT, nullable=False)
    scope: Mapped[str] = mapped_column(TEXT, nullable=False)  # market|broker|platform
    message: Mapped[str] = mapped_column(TEXT, nullable=False)
    price_band: Mapped[dict | None] = mapped_column(JSONB)
    counters: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    facts: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    resume: Mapped[str | None] = mapped_column(TEXT)
    session_access: Mapped[str | None] = mapped_column(TEXT)  # full|held
    session_id: Mapped[str | None] = mapped_column(TEXT)
    trace_id: Mapped[str | None] = mapped_column(TEXT)
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )


class OmsTrade(Base):
    __tablename__ = "oms_trade"
    __table_args__ = (
        Index("ix_oms_trade_account_traded", "account_id", "traded_at"),
        Index("ix_oms_trade_order", "order_id"),
        Index("ix_oms_trade_code_traded", "code", "traded_at"),
        # 开盘竞价幂等：同一订单最多一笔 `open_auction` 成交（R10）。
        Index(
            "uq_oms_trade_open_auction_order",
            "order_id",
            unique=True,
            postgresql_where=text("match_type = 'open_auction'"),
        ),
        # 库内 CHECK（数据一致性 P2-6，迁移 `20261297_trading_checks`）。
        CheckConstraint("qty > 0", name="qty_positive"),
        CheckConstraint("price > 0", name="price_positive"),
        CheckConstraint(
            "amount = round(price * qty, 2)", name="amount_matches_price_qty"
        ),
        CheckConstraint("commission >= 0", name="commission_non_negative"),
        CheckConstraint("stamp_tax >= 0", name="stamp_tax_non_negative"),
        CheckConstraint("transfer_fee >= 0", name="transfer_fee_non_negative"),
        CheckConstraint(
            "fee = commission + stamp_tax + transfer_fee", name="fee_sum"
        ),
        CheckConstraint("side IN ('buy', 'sell')", name="side_valid"),
        CheckConstraint(
            "match_type IN ('continuous', 'open_auction')", name="match_type_valid"
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ID, ForeignKey("oms_order.id"), nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("capital_account.id"), nullable=False
    )
    code: Mapped[str] = mapped_column(TEXT, nullable=False)
    side: Mapped[str] = mapped_column(TEXT, nullable=False)
    price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    fee: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)  # 费用合计
    commission: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    stamp_tax: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    transfer_fee: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    traded_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    #: continuous（五档吃单）/ open_auction（09:25 开盘价一次性撮合）
    match_type: Mapped[str] = mapped_column(
        TEXT, nullable=False, server_default=text("'continuous'")
    )
    # 卖出成交的已实现盈亏（含费用；买入为 0）。预算/评价按成交不可变流水重算，
    # 部分成交、撤单、重启与重放都不会重复扣预算。
    realized_pnl: Mapped[Decimal] = mapped_column(
        AMOUNT, nullable=False, server_default=text("0"), default=Decimal("0.00")
    )


class OmsAuctionSettlement(Base):
    """开盘集合竞价结算台账：`(trade_date, code)` 一条。

    用途（`docs/design/auction-matching-research.md` §5.8）：
    - 幂等：同一天同一票已 settled 就不再重算（订单侧还有 `auction_pending`
      与成交唯一索引兜底，台账只是第一道短路）；
    - 可追溯：开盘价取自 auction_daily 还是实时行情、结算了几单、还是 gap，
      事后能查，不用靠日志。
    """

    __tablename__ = "oms_auction_settlement"
    __table_args__ = (
        UniqueConstraint(
            "trade_date", "code", name="uq_oms_auction_settlement_date_code"
        ),
        Index("ix_oms_auction_settlement_status", "trade_date", "status"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    code: Mapped[str] = mapped_column(TEXT, nullable=False)
    # 精度对齐库与 docs/data-model.md（迁移 20261279 建的是 numeric(12,3)，
    # 见 item 101）：比项目统一价格口径 PRICE(10,3) 更宽，只会更安全；
    # 保持模型跟库走，避免为收窄精度写一条重建表的迁移。
    auction_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    status: Mapped[str] = mapped_column(TEXT, nullable=False)  # settled | partial | gap
    source: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    filled_orders: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    filled_qty: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    gap: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    created_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class OmsPosition(Base):
    __tablename__ = "oms_position"
    __table_args__ = (
        UniqueConstraint("account_id", "code"),
        Index("ix_oms_position_code", "code"),
        # 库内 CHECK（数据一致性 P2-6，迁移 `20261297_trading_checks`）：数量非负，
        # T+1 可卖量不超总量，挂单冻结不超可卖量（`sellable_qty >= 0`）。
        CheckConstraint("qty_total >= 0", name="qty_total_non_negative"),
        CheckConstraint("qty_available >= 0", name="qty_available_non_negative"),
        CheckConstraint("frozen_qty >= 0", name="frozen_qty_non_negative"),
        CheckConstraint("qty_available <= qty_total", name="available_within_total"),
        CheckConstraint("frozen_qty <= qty_available", name="frozen_within_available"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("capital_account.id"), nullable=False
    )
    code: Mapped[str] = mapped_column(TEXT, nullable=False)
    qty_total: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    qty_available: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    frozen_qty: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    cost_price: Mapped[Decimal] = mapped_column(
        Numeric(10, 4), nullable=False, server_default=text("0.0000")
    )
    last_price: Mapped[Decimal] = mapped_column(
        PRICE, nullable=False, server_default=text("0.000")
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class OmsLedger(Base):
    __tablename__ = "oms_ledger"
    __table_args__ = (
        Index("ix_oms_ledger_account_date", "account_id", "trade_date"),
        Index("ix_oms_ledger_ref", "ref_id"),
        # 幂等键：同一笔业务只落一条流水（NULL 不参与唯一）
        Index(
            "uq_oms_ledger_dedupe",
            "dedupe_key",
            unique=True,
            postgresql_where=text("dedupe_key IS NOT NULL"),
            sqlite_where=text("dedupe_key IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("capital_account.id"), nullable=False
    )
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    type: Mapped[str] = mapped_column(TEXT, nullable=False)  # buy/sell/fee
    delta_cash: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    delta_qty: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    balance_after: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    ref_id: Mapped[int | None] = mapped_column(ID)
    note: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    dedupe_key: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class OmsRoll(Base):
    __tablename__ = "oms_roll"
    __table_args__ = (UniqueConstraint("account_id", "trade_date"),)

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("capital_account.id"), nullable=False
    )
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'done'"))
    skip_reason: Mapped[str | None] = mapped_column(TEXT)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class AgentAccountBinding(Base):
    """agent ↔ 证券账户授权（`docs/data-model.md` §5）。

    账户归属人仍是 `capital_account.principal_id`；这里回答「谁在用这个账户」。
    `revoked_at` 为软撤销：保留授权历史，重绑同一对时清空即可。
    一个 agent 可绑多个账户；**一个账户同时只能绑一个 agent**
    （`uq_agent_account_binding_account_active` 兜底）。
    """

    __tablename__ = "agent_account_binding"
    __table_args__ = (
        UniqueConstraint("agent_id", "account_id", name="uq_agent_account_binding"),
        Index("ix_agent_account_binding_agent", "agent_id", "revoked_at"),
        Index("ix_agent_account_binding_account", "account_id", "revoked_at"),
        Index("ix_agent_account_binding_owner", "owner_user_id"),
        Index(
            "uq_agent_account_binding_default",
            "agent_id",
            unique=True,
            postgresql_where=text("is_default AND revoked_at IS NULL"),
        ),
        # 一账户最多一个在用中的 agent（并发下由 DB 挡住，应用层先给友好错误）
        Index(
            "uq_agent_account_binding_account_active",
            "account_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("capital_account.id", ondelete="RESTRICT"), nullable=False
    )
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    source: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'user'"))
    created_by: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    revoked_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)


class RiskBreaker(Base):
    """熔断记录（`docs/risk-control.md` §五 事故态）。

    一个账户、一个交易日、一种熔断只留一条（唯一约束），当日有效；
    解除只改 `status`，不删行——事故态要留痕。
    """

    __tablename__ = "risk_breaker"
    __table_args__ = (
        UniqueConstraint("account_id", "kind", "day", name="uq_risk_breaker_account_day_kind"),
        Index("ix_risk_breaker_status_day", "status", "day"),
        # 删 agent / 删号清库按 `agent_id` 删熔断行（`SqlUserPurge` / `DeleteAgent`
        # 都在持锁事务里）；同 `ix_oms_order_agent_id`，避免锁内全表扫。
        Index("ix_risk_breaker_agent_id", "agent_id"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(TEXT, nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("capital_account.id"), nullable=False
    )
    principal_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    day: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'active'"))
    loss_pct: Mapped[Decimal] = mapped_column(Numeric(7, 6), nullable=False)
    limit_pct: Mapped[Decimal] = mapped_column(Numeric(7, 6), nullable=False)
    equity: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    day_start_equity: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    note: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    triggered_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    cleared_at: Mapped[datetime | None] = mapped_column(TZ)
    cleared_by: Mapped[str | None] = mapped_column(TEXT)
    # 细分原因（anomaly 的 order_amount/hourly/daily、protection_failed 的 stop_leg_failed…）；
    # 现有 unique(account_id, kind, day) 不变。
    rule: Mapped[str | None] = mapped_column(TEXT)


class UserCapital(Base):
    """用户级本金池：真钱先归这里，再分配到账户（一个 user principal 一行）。"""

    __tablename__ = "user_capital"
    __table_args__ = (
        UniqueConstraint("principal_id", name="uq_user_capital_principal"),
        # 库内 CHECK（数据一致性 P2-6，迁移 `20261297_trading_checks`）。
        CheckConstraint("total_capital >= 0", name="total_capital_non_negative"),
        CheckConstraint(
            "available_capital >= 0", name="available_capital_non_negative"
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    principal_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    # 累计获得的本金：管理员充值累加，只增不减
    total_capital: Mapped[Decimal] = mapped_column(
        AMOUNT, nullable=False, server_default=text("1000000.00")
    )
    # 池中可用：分配扣、转出/归档回流加
    available_capital: Mapped[Decimal] = mapped_column(
        AMOUNT, nullable=False, server_default=text("1000000.00")
    )
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class CapitalTransfer(Base):
    """本金流水（append-only）：分配 / 转出 / 归档回流 / 管理员充值。"""

    __tablename__ = "capital_transfer"
    __table_args__ = (
        Index(
            "ix_capital_transfer_principal_created",
            "principal_id",
            "created_at",
        ),
        Index("ix_capital_transfer_account", "account_id"),
        Index(
            "uq_capital_transfer_dedupe",
            "dedupe_key",
            unique=True,
            postgresql_where=text("dedupe_key IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    principal_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    account_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(TEXT, nullable=False)
    amount: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    pool_balance_after: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    account_balance_after: Mapped[Decimal | None] = mapped_column(AMOUNT)
    note: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    operator: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    dedupe_key: Mapped[str | None] = mapped_column(TEXT)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())


class AccountEquityDaily(Base):
    """日终权益快照（`docs/data-model.md` §账户权益快照）。

    **为什么要有这张表**：`capital_account.day_start_equity` 只存「今天」，每天 09:20
    被 `record_day_start_equity` 覆盖，所以日历问「上周三赚了多少」无从回溯。这里每天
    收盘后落一行，日历按 `(account_id, trade_date)` 区间读。

    `net_flow` = 当日至上一交易日之间的净出入金（正=流入、负=流出），只汇总
    `oms_ledger` 里的资金通道流水（见 `trading/domain/equity_daily.py`）。买卖成交不算
    出入金——现金换持仓是账户内部转换。

    **幂等**：`uq_account_equity_daily_account_date` 唯一约束，同一天重跑只更新不新增；
    这条唯一索引同时承担日历 `(account_id, trade_date BETWEEN ...)` 的区间查询，
    不再重复建同列索引。
    """

    __tablename__ = "account_equity_daily"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "trade_date", name="uq_account_equity_daily_account_date"
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("capital_account.id", ondelete="CASCADE"), nullable=False
    )
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    # 收盘权益 = 现金 + 持仓市值（按收盘行情重估）
    equity_close: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    cash_close: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False)
    # 净出入金：正=流入（充值/奖金/退款），负=流出（提现/报名费/归档回流）
    net_flow: Mapped[Decimal] = mapped_column(AMOUNT, nullable=False, server_default=text("0.00"))
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class TradeRule(Base):
    """Agent 自己的交易规则（片 B · 自主进化 Phase 2，`docs/data-model.md` §trade_rule）。

    规则归 agent（`agent_id`），不建跨域 FK（同 `risk_breaker.agent_id` 的口径）；
    `(agent_id, rule_type)` 唯一——同一类型一条，避免同一个纪律写两遍互相打架。
    `enabled` 预留给 owner 管理端：本轮只建表与读写入口，管理端展示放后续片。
    """

    __tablename__ = "trade_rule"
    __table_args__ = (
        UniqueConstraint("agent_id", "rule_type", name="uq_trade_rule_agent_type"),
        Index("ix_trade_rule_agent_enabled", "agent_id", "enabled"),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    rule_type: Mapped[str] = mapped_column(TEXT, nullable=False)
    params: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    # agent（复盘沉淀）/ owner（管理端下发）：本轮只写 agent，字段先留给 owner 管理端。
    source: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("'agent'"))
    note: Mapped[str] = mapped_column(TEXT, nullable=False, server_default=text("''"))
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
