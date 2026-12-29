"""S1+S2：开盘集合竞价撮合（时段字段 + 竞价结算记录）。

设计：`docs/design/auction-matching-research.md` §5.9。三件事：

- `oms_order.auction_pending`：09:15–09:30 的普通委托先挂进竞价池，09:25 统一结算；
  部分索引只覆盖真在竞价池里的行（绝大多数历史单为 false，不占空间）。
- `oms_trade.match_type`：`open_auction` / `continuous`。唯一部分索引
  `uq_oms_trade_open_auction_order` 保证「一张委托在开盘竞价里最多成交一笔」，
  这是 09:25 结算重复跑时最后一道幂等闸（研究 R10）。
- `oms_auction_settlement`：按 `(trade_date, code)` 记录开盘价来源与结算结果，
  既是幂等键，也是「开盘价从哪来 / 为什么没结算」的审计证据。

Revision ID: 20261279_auction_matching
Revises: 20261278_fact_valuation
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261279_auction_matching"
down_revision = "20261279_screen_request"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "oms_order",
        sa.Column(
            "auction_pending",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.create_index(
        "ix_oms_order_auction_pending",
        "oms_order",
        ["submitted_at"],
        postgresql_where=sa.text("auction_pending"),
    )

    op.add_column(
        "oms_trade",
        sa.Column(
            "match_type",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'continuous'"),
        ),
    )
    op.create_index(
        "uq_oms_trade_open_auction_order",
        "oms_trade",
        ["order_id"],
        unique=True,
        postgresql_where=sa.text("match_type = 'open_auction'"),
    )

    op.create_table(
        "oms_auction_settlement",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("auction_price", sa.Numeric(12, 3), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "filled_orders", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column("filled_qty", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("gap", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "trade_date", "code", name="uq_oms_auction_settlement_date_code"
        ),
    )
    op.create_index(
        "ix_oms_auction_settlement_status",
        "oms_auction_settlement",
        ["trade_date", "status"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_oms_auction_settlement_status", table_name="oms_auction_settlement"
    )
    op.drop_table("oms_auction_settlement")
    op.drop_index("uq_oms_trade_open_auction_order", table_name="oms_trade")
    op.drop_column("oms_trade", "match_type")
    op.drop_index("ix_oms_order_auction_pending", table_name="oms_order")
    op.drop_column("oms_order", "auction_pending")
