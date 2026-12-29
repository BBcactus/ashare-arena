"""S8：`fact_indicator_daily` 选股指标物化表（P1 指标层）。

设计：`docs/design/stock-screener-design.md` §8.2 S8 行 + 需求文档 §6。
列由 `analysis/domain/indicators.py` 注册表生成（30 列；新增指标 = 注册表一行
+ 迁移加一列），读写两侧用 `analysis/infrastructure/indicator_table.py` 同一份
列定义，不各写一遍。

口径：
- PK `(trade_date, code)`；按年 RANGE 分区（PG 要求分区键进主键）；
- 值一律可空：数据不足 `min_bars` 写 NULL，**不写 0**（停牌/次新靠 NULL 区分）；
- `data_version` 同一天同一批数据一个短哈希（sha1 前 16），`computed_at` 是落库时刻；
- 查询侧（screen）只读本表，不在查询时做窗口扫描。

Revision ID: 20261210_indicator_daily
Revises: 20261281_auction_frame
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261210_indicator_daily"
down_revision = "20261281_auction_frame"
branch_labels = None
depends_on = None

#: (列名, 类型)：与 analysis/domain/indicators.py 的 MATERIALIZED_SPECS 逐行对齐。
INDICATOR_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("ma5", sa.Numeric(18, 4)),
    ("ma10", sa.Numeric(18, 4)),
    ("ma20", sa.Numeric(18, 4)),
    ("ma60", sa.Numeric(18, 4)),
    ("ema12", sa.Numeric(18, 4)),
    ("ema26", sa.Numeric(18, 4)),
    ("vol_ma5", sa.Numeric(18, 4)),
    ("vol_ma10", sa.Numeric(18, 4)),
    ("vol_ma20", sa.Numeric(18, 4)),
    ("vol_ma60", sa.Numeric(18, 4)),
    ("vol_mult_5", sa.Numeric(14, 6)),
    ("vol_mult_10", sa.Numeric(14, 6)),
    ("vol_mult_20", sa.Numeric(14, 6)),
    ("vol_mult_60", sa.Numeric(14, 6)),
    ("change_pct_2d", sa.Numeric(14, 6)),
    ("change_pct_10d", sa.Numeric(14, 6)),
    ("change_pct_20d", sa.Numeric(14, 6)),
    ("change_pct_60d", sa.Numeric(14, 6)),
    ("up_from_low_20", sa.Numeric(14, 6)),
    ("up_from_low_60", sa.Numeric(14, 6)),
    ("drawdown_from_high_20", sa.Numeric(14, 6)),
    ("drawdown_from_high_60", sa.Numeric(14, 6)),
    ("box_high_20", sa.Numeric(18, 4)),
    ("box_high_60", sa.Numeric(18, 4)),
    ("box_low_20", sa.Numeric(18, 4)),
    ("box_low_60", sa.Numeric(18, 4)),
    ("box_amp_20", sa.Numeric(14, 6)),
    ("box_amp_60", sa.Numeric(14, 6)),
    ("box_days_20", sa.Integer()),
    ("box_days_60", sa.Integer()),
)

#: 分区先建 2024–2027，其余落 default；后续年份再按需 `ATTACH PARTITION`。
_YEARS = (2024, 2025, 2026, 2027)


def upgrade() -> None:
    op.create_table(
        "fact_indicator_daily",
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("data_version", sa.Text(), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        *(sa.Column(name, type_, nullable=True) for name, type_ in INDICATOR_COLUMNS),
        sa.PrimaryKeyConstraint("trade_date", "code"),
        postgresql_partition_by="RANGE (trade_date)",
    )
    for year in _YEARS:
        op.execute(
            f"CREATE TABLE fact_indicator_daily_{year} PARTITION OF fact_indicator_daily "
            f"FOR VALUES FROM ('{year}-01-01') TO ('{year + 1}-01-01')"
        )
    op.execute(
        "CREATE TABLE fact_indicator_daily_default PARTITION OF fact_indicator_daily DEFAULT"
    )


def downgrade() -> None:
    op.drop_table("fact_indicator_daily")
