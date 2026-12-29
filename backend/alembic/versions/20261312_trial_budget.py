"""策略试验预算与打法晋级/退役（item 635）。

三处变更（`docs/trial-budget.md` / `docs/data-model.md` §9、§12）：

- `trial_budget`：按账户 + 打法版本的一笔小额风险试验预算。**不是资金池**：
  `baseline_equity` 只是创建时对现有模拟账户权益的快照（约束参照系），资金、
  冻结、账本仍全部走 `capital_account` / `oms_*`；本表不碰本金池与账户分配。
- `trial_budget_event`：状态迁移的 append-only 轨迹（created/updated/paused/
  resumed/retired/exhausted/expired），带触发原因、计算依据 `evidence` 与 `as_of`。
  终态事件按 `(budget_id, to_status)` 建部分唯一索引，保证重复事件/重放不会重复停用。
- `oms_order` 新增归属列：`trial_budget_id` / `playbook_key` / `playbook_version`，
  订单进入既有风控与撮合链路时携带试验归属（跨域只存 id/key，不建 FK）。
- `oms_trade` 新增 `realized_pnl`：卖出成交的已实现盈亏（含费用），供试验预算与
  评价按**不可变成交流水**重算亏损/回撤——不维护可变计数器，天然幂等。

Revision ID: 20261312_trial_budget
Revises: 20261311_trade_journal
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261312_trial_budget"
down_revision = "20261311_trade_journal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "trial_budget",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("playbook_key", sa.Text(), nullable=False),
        sa.Column("playbook_version", sa.Integer(), nullable=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "status", sa.Text(), server_default=sa.text("'active'"), nullable=False
        ),
        sa.Column("baseline_equity", sa.Numeric(18, 2), nullable=False),
        sa.Column("baseline_as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("max_loss_per_trade", sa.Numeric(18, 2), nullable=True),
        sa.Column("max_daily_loss", sa.Numeric(18, 2), nullable=True),
        sa.Column("max_cumulative_loss", sa.Numeric(18, 2), nullable=True),
        sa.Column("max_drawdown_pct", sa.Numeric(7, 4), nullable=True),
        sa.Column("max_position_pct", sa.Numeric(7, 4), nullable=True),
        sa.Column("max_trades_total", sa.Integer(), nullable=True),
        sa.Column("max_trades_per_day", sa.Integer(), nullable=True),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status_reason", sa.Text(), nullable=True),
        sa.Column(
            "trigger_evidence",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "status_changed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column("created_by_type", sa.Text(), nullable=False),
        sa.Column("created_by_id", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "account_id", "idempotency_key", name="uq_trial_budget_account_idem"
        ),
        sa.CheckConstraint(
            "status IN ('active', 'paused', 'exhausted', 'expired', 'retired')",
            name="status_valid",
        ),
        sa.CheckConstraint("baseline_equity >= 0", name="baseline_non_negative"),
        sa.CheckConstraint(
            "max_loss_per_trade IS NULL OR max_loss_per_trade > 0",
            name="max_loss_per_trade_positive",
        ),
        sa.CheckConstraint(
            "max_daily_loss IS NULL OR max_daily_loss > 0",
            name="max_daily_loss_positive",
        ),
        sa.CheckConstraint(
            "max_cumulative_loss IS NULL OR max_cumulative_loss > 0",
            name="max_cumulative_loss_positive",
        ),
        sa.CheckConstraint(
            "max_drawdown_pct IS NULL OR (max_drawdown_pct > 0 AND max_drawdown_pct <= 1)",
            name="max_drawdown_pct_range",
        ),
        sa.CheckConstraint(
            "max_position_pct IS NULL OR (max_position_pct > 0 AND max_position_pct <= 1)",
            name="max_position_pct_range",
        ),
        sa.CheckConstraint(
            "max_trades_total IS NULL OR max_trades_total >= 1",
            name="max_trades_total_positive",
        ),
        sa.CheckConstraint(
            "max_trades_per_day IS NULL OR max_trades_per_day >= 1",
            name="max_trades_per_day_positive",
        ),
    )
    op.create_index("ix_trial_budget_account_id", "trial_budget", ["account_id"])
    op.create_index("ix_trial_budget_agent_id", "trial_budget", ["agent_id"])
    op.create_index(
        "ix_trial_budget_account_status_key",
        "trial_budget",
        ["account_id", "status", "playbook_key"],
    )
    op.create_index("ix_trial_budget_playbook_key", "trial_budget", ["playbook_key"])

    op.create_table(
        "trial_budget_event",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("budget_id", sa.BigInteger(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("from_status", sa.Text(), nullable=True),
        sa.Column("to_status", sa.Text(), nullable=False),
        sa.Column("reason_code", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "evidence",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor_type", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.Text(), nullable=False),
        sa.Column("trace_id", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["budget_id"], ["trial_budget.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "event_type IN ('created', 'updated', 'paused', 'resumed', 'retired', "
            "'exhausted', 'expired')",
            name="event_type_valid",
        ),
    )
    op.create_index(
        "ix_trial_budget_event_budget_created",
        "trial_budget_event",
        ["budget_id", "created_at"],
    )
    op.execute(
        """
        CREATE UNIQUE INDEX uq_trial_budget_terminal_event
        ON trial_budget_event (budget_id, to_status)
        WHERE event_type IN ('exhausted', 'expired', 'retired')
        """
    )

    op.add_column("oms_order", sa.Column("trial_budget_id", sa.BigInteger(), nullable=True))
    op.add_column("oms_order", sa.Column("playbook_key", sa.Text(), nullable=True))
    op.add_column("oms_order", sa.Column("playbook_version", sa.Integer(), nullable=True))
    op.create_index(
        "ix_oms_order_trial_budget_id", "oms_order", ["trial_budget_id"]
    )
    op.create_index(
        "ix_oms_order_account_trial_status",
        "oms_order",
        ["account_id", "trial_budget_id", "status"],
    )

    op.add_column(
        "oms_trade",
        sa.Column(
            "realized_pnl",
            sa.Numeric(18, 2),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("oms_trade", "realized_pnl")
    op.drop_index("ix_oms_order_account_trial_status", table_name="oms_order")
    op.drop_index("ix_oms_order_trial_budget_id", table_name="oms_order")
    op.drop_column("oms_order", "playbook_version")
    op.drop_column("oms_order", "playbook_key")
    op.drop_column("oms_order", "trial_budget_id")
    op.execute("DROP INDEX IF EXISTS uq_trial_budget_terminal_event")
    op.drop_index(
        "ix_trial_budget_event_budget_created", table_name="trial_budget_event"
    )
    op.drop_table("trial_budget_event")
    op.drop_index("ix_trial_budget_playbook_key", table_name="trial_budget")
    op.drop_index("ix_trial_budget_account_status_key", table_name="trial_budget")
    op.drop_index("ix_trial_budget_agent_id", table_name="trial_budget")
    op.drop_index("ix_trial_budget_account_id", table_name="trial_budget")
    op.drop_table("trial_budget")
