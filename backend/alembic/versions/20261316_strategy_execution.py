"""声明式盘中策略 S3 执行表与委托归属列（item 641：策略模拟盘执行、自动停用与风控闭环）。

- `strategy_fill`：策略成交归属（一笔 `oms_trade` 至多一条，`trade_id` 唯一；幂等）。
- `strategy_position`：策略版本级持仓（`(version_id, code)` 唯一；移动平均成本口径）。
- `oms_order` 新增 `strategy_rule_id` / `strategy_version_id` / `strategy_signal_id`
  与两条归属索引；既有交易约束/资金模型不变。

设计口径见 `docs/design/intraday-strategy-execution.md` §8.4。

Revision ID: 20261316_strategy_execution
Revises: 20261315_strategy_gate_shadow
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy import text

from alembic import op

revision = "20261316_strategy_execution"
down_revision = "20261315_strategy_gate_shadow"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "strategy_fill",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("trade_id", sa.BigInteger(), nullable=False),
        sa.Column("order_id", sa.BigInteger(), nullable=False),
        sa.Column("rule_id", sa.BigInteger(), nullable=False),
        sa.Column("version_id", sa.BigInteger(), nullable=False),
        sa.Column("signal_id", sa.BigInteger(), nullable=True),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("side", sa.Text(), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("price", sa.Numeric(12, 2), nullable=False),
        sa.Column("amount", sa.Numeric(16, 2), nullable=False),
        sa.Column("fee", sa.Numeric(12, 2), server_default=text("0"), nullable=False),
        sa.Column("realized_pnl", sa.Numeric(16, 2), nullable=True),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("traded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("side IN ('buy', 'sell')", name="ck_strategy_fill_side"),
        sa.ForeignKeyConstraint(
            ["version_id"], ["strategy_rule_version.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("trade_id", name="uq_strategy_fill_trade_id"),
    )
    op.create_index(
        "ix_strategy_fill_version_day",
        "strategy_fill",
        ["version_id", "trade_date"],
    )
    op.create_index(
        "ix_strategy_fill_account_traded",
        "strategy_fill",
        ["account_id", sa.text("traded_at DESC")],
    )

    op.create_table(
        "strategy_position",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("version_id", sa.BigInteger(), nullable=False),
        sa.Column("rule_id", sa.BigInteger(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column(
            "qty", sa.Integer(), server_default=text("0"), nullable=False
        ),
        sa.Column(
            "avg_cost",
            sa.Numeric(12, 4),
            server_default=text("0"),
            nullable=False,
        ),
        sa.Column("last_trade_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["version_id"], ["strategy_rule_version.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("version_id", "code", name="uq_strategy_position"),
    )
    op.create_index(
        "ix_strategy_position_account",
        "strategy_position",
        ["account_id", "version_id"],
    )

    op.add_column(
        "oms_order", sa.Column("strategy_rule_id", sa.BigInteger(), nullable=True)
    )
    op.add_column(
        "oms_order", sa.Column("strategy_version_id", sa.BigInteger(), nullable=True)
    )
    op.add_column(
        "oms_order", sa.Column("strategy_signal_id", sa.BigInteger(), nullable=True)
    )
    op.create_index(
        "ix_oms_order_strategy_version_id", "oms_order", ["strategy_version_id"]
    )
    op.create_index(
        "ix_oms_order_strategy_account_status",
        "oms_order",
        ["account_id", "strategy_version_id", "status"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_oms_order_strategy_account_status", table_name="oms_order"
    )
    op.drop_index("ix_oms_order_strategy_version_id", table_name="oms_order")
    op.drop_column("oms_order", "strategy_signal_id")
    op.drop_column("oms_order", "strategy_version_id")
    op.drop_column("oms_order", "strategy_rule_id")

    op.drop_index(
        "ix_strategy_position_account", table_name="strategy_position"
    )
    op.drop_table("strategy_position")
    op.drop_index(
        "ix_strategy_fill_account_traded", table_name="strategy_fill"
    )
    op.drop_index("ix_strategy_fill_version_day", table_name="strategy_fill")
    op.drop_table("strategy_fill")
