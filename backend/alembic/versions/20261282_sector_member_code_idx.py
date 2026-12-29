"""S9：`sector_member(code)` 反查索引（板块聚合字段）。

设计：`docs/design/stock-screener-design.md` §8.2 S9 行。`sector_member` 现有
主键是 `(board_code, code)`，只能按板块查成员；S9 要按「个股 → 所属板块」反查
（选股结果里每只票都要知道自己属于哪些板块），没有 `code` 索引就是全表扫。

`sector_daily(trade_date)` / `sector_flow_daily(trade_date)` 已有单列索引
（`ix_sector_daily_trade_date` / `ix_sector_flow_daily_date`），本片不重复建。

Revision ID: 20261282_sector_member_code_idx
Revises: 20261210_indicator_daily
"""

from __future__ import annotations

from alembic import op

revision = "20261282_sector_member_code_idx"
down_revision = "20261210_indicator_daily"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_sector_member_code"


def upgrade() -> None:
    op.create_index(INDEX_NAME, "sector_member", ["code"], unique=False)


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="sector_member")
