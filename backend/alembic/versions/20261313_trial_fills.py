"""试验成交归属分片表 `trial_budget_trade`（item 635 审查修复）。

按试验预算自身的移动平均成本核算已实现盈亏：买入全量归属、显式归属卖出按试验
未平仓上限分片、未归属普通卖出按账户+代码对试验未平仓（最早开仓优先）分片，
不把账户全仓均价混入试验，也不留幽灵持仓。`(trade_id, budget_id)` 唯一保证重复
事件/重启/重放不重复归属；`oms_trade.realized_pnl` 汇总本次成交归属的试验已实现。

Revision ID: 20261313_trial_fills
Revises: 20261312_trial_budget
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261313_trial_fills"
down_revision = "20261312_trial_budget"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "trial_budget_trade",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("budget_id", sa.BigInteger(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("trade_id", sa.BigInteger(), nullable=False),
        sa.Column("order_id", sa.BigInteger(), nullable=True),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("side", sa.Text(), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("price", sa.Numeric(18, 2), nullable=False),
        sa.Column("amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("fee", sa.Numeric(18, 2), nullable=False),
        sa.Column(
            "cost_basis_removed",
            sa.Numeric(18, 2),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "realized_pnl", sa.Numeric(18, 2), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("traded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["budget_id"], ["trial_budget.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "trade_id", "budget_id", name="uq_trial_budget_trade_trade_budget"
        ),
        sa.CheckConstraint("side IN ('buy', 'sell')", name="side_valid"),
        sa.CheckConstraint("qty > 0", name="qty_positive"),
        sa.CheckConstraint(
            "price >= 0 AND amount >= 0 AND fee >= 0", name="amounts_non_negative"
        ),
    )
    op.create_index(
        "ix_trial_budget_trade_budget_traded",
        "trial_budget_trade",
        ["budget_id", "traded_at", "id"],
    )
    op.create_index(
        "ix_trial_budget_trade_account_code",
        "trial_budget_trade",
        ["account_id", "code", "traded_at"],
    )
    op.create_index(
        "ix_trial_budget_trade_trade_id", "trial_budget_trade", ["trade_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_trial_budget_trade_trade_id", table_name="trial_budget_trade")
    op.drop_index("ix_trial_budget_trade_account_code", table_name="trial_budget_trade")
    op.drop_index("ix_trial_budget_trade_budget_traded", table_name="trial_budget_trade")
    op.drop_table("trial_budget_trade")
