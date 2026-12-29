"""S2：`fact_valuation` 日频估值/量比/市值。

设计：`docs/design/stock-screener-design.md` §4.1。为什么单独一张表而不塞
`kline_daily` / `stock_flow`：估值来自东财 `ulist` 的另一条采集链路，只有「当前
时点」值；OHLC 与资金流的采集时点/失败模式/回补能力都不同。混表会让「OHLC 有、
估值没采到」变成整行缺，未来财务回填 PE 时也无法区分源值与派生值。

口径：
- `pe_ttm` / `pb` / `volume_ratio` 是倍数（亏损 PE 可为负），`numeric(12,4)`；
- `total_cap` / `float_cap` 单位元，`numeric(18,2)`；
- `ps_ttm` 留给 P1 `fact_finance` 回填，本片不写；
- `source` / `as_of` / `ingested_at` 双时间戳口径同其它采集表；
- 主键 `(code, trade_date)`：同日重跑只补 NULL（见仓储 upsert）。

Revision ID: 20261278_fact_valuation
Revises: 20261278_sec_refresh01
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261278_fact_valuation"
down_revision = "20261278_sec_refresh01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "fact_valuation",
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("pe_ttm", sa.Numeric(12, 4), nullable=True),
        sa.Column("pb", sa.Numeric(12, 4), nullable=True),
        sa.Column("ps_ttm", sa.Numeric(12, 4), nullable=True),
        sa.Column("volume_ratio", sa.Numeric(12, 4), nullable=True),
        sa.Column("total_cap", sa.Numeric(18, 2), nullable=True),
        sa.Column("float_cap", sa.Numeric(18, 2), nullable=True),
        sa.Column(
            "source", sa.Text(), nullable=False, server_default="eastmoney"
        ),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "ingested_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("code", "trade_date", name="pk_fact_valuation"),
    )
    op.create_index(
        "ix_fact_valuation_date",
        "fact_valuation",
        ["trade_date"],
        postgresql_include=[
            "pe_ttm",
            "pb",
            "volume_ratio",
            "total_cap",
            "float_cap",
        ],
    )


def downgrade() -> None:
    op.drop_index("ix_fact_valuation_date", table_name="fact_valuation")
    op.drop_table("fact_valuation")
