"""S1：`auction_frame` 集合竞价过程帧（09:15–09:25 逐帧虚拟匹配状态）。

设计：`docs/design/auction-process-capture.md` §4.1。与 `auction_daily` 的分工：
后者一天一行、只留 09:25 定盘结果（开盘价/竞价额）；本表按
`(code, trade_date, captured_at)` 存过程，用于复盘「虚拟匹配价怎么走到开盘价」
与事后判断数据源是不是活的。

口径：
- `captured_at` 是**本地抓取时刻**（截断到秒），`source_ts` 是源端时间戳，两者都留；
- 缺数据留 NULL，不写 0（`unmatched_volume` / `unmatched_side` 推不出就空）；
- `match_price` / 前收 / 买卖一价 `numeric(10,3)`，`match_amount` 元 `numeric(18,2)`，
  `change_pct` 是**比例**（+9.99% → 0.0999）`numeric(7,4)`；
- 双时间戳 `source_ts`（可空）+ `ingested_at`（落库时刻，默认 `now()`）；
- 只读：matcher / 风控**不读**本表（竞价撮合规则是最大成交量，不是五档逐档吃单）。

Revision ID: 20261281_auction_frame
Revises: 20261280_auction_settled_wake
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261281_auction_frame"
down_revision = "20261280_auction_settled_wake"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "auction_frame",
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_ts", sa.DateTime(timezone=True), nullable=True),
        sa.Column("match_price", sa.Numeric(10, 3), nullable=True),
        sa.Column("match_volume", sa.BigInteger(), nullable=True),
        sa.Column("match_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("unmatched_volume", sa.BigInteger(), nullable=True),
        sa.Column("unmatched_side", sa.Text(), nullable=True),
        sa.Column("bid1_price", sa.Numeric(10, 3), nullable=True),
        sa.Column("bid1_volume", sa.BigInteger(), nullable=True),
        sa.Column("ask1_price", sa.Numeric(10, 3), nullable=True),
        sa.Column("ask1_volume", sa.BigInteger(), nullable=True),
        sa.Column("prev_close", sa.Numeric(10, 3), nullable=True),
        sa.Column("change_pct", sa.Numeric(7, 4), nullable=True),
        sa.Column("source", sa.Text(), nullable=True),
        sa.Column(
            "ingested_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("code", "trade_date", "captured_at"),
    )
    op.create_index(
        "ix_auction_frame_date_time",
        "auction_frame",
        ["trade_date", "captured_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_auction_frame_date_time", table_name="auction_frame")
    op.drop_table("auction_frame")
