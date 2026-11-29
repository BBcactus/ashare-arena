"""watch_item 加创建时快照三列：加入价 / 加入时涨跌幅 / 加入时行情时间

自选池要显示「加入自选时的股价、当时的涨跌幅」。三者都是**创建时刻的快照**，
写入后不再随行情变化（「加入后涨跌幅」是前端用现价与 `add_price` 现算的派生值，
后端不存）。全部 nullable：历史行与「创建时拿不到行情」的行保持 NULL，
不拿 0 冒充快照。

Revision ID: 20261237_watchprice01
Revises: 20261236_driftalign01
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "20261237_watchprice01"
down_revision: str | None = "20261236_driftalign01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("watch_item", sa.Column("add_price", sa.Numeric(18, 4), nullable=True))
    op.add_column(
        "watch_item", sa.Column("add_change_pct", sa.Numeric(18, 6), nullable=True)
    )
    op.add_column(
        "watch_item",
        sa.Column("add_quote_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("watch_item", "add_quote_at")
    op.drop_column("watch_item", "add_change_pct")
    op.drop_column("watch_item", "add_price")
