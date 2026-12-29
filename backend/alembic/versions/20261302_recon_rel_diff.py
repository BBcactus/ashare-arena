"""板块资金对拍的 rel_diff 列放宽到 numeric(12,4)。

`RATIO` 是 `numeric(7,4)`（上限 999.9999）。对拍是「本地 Σ成分股 vs 上游板块净额」
的相对偏差，上游净额趋零时比值可到千级——2026-12-17 15:50 收盘对拍直接
`numeric field overflow`，整条任务失败。rel_diff 没有天然上界，放宽两位整数位。

Revision ID: 20261302_recon_rel_diff
Revises: 20261301_commitment
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261302_recon_rel_diff"
down_revision = "20261301_commitment"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "sector_flow_recon",
        "max_rel_diff",
        existing_type=sa.Numeric(7, 4),
        type_=sa.Numeric(12, 4),
        existing_nullable=True,
    )
    op.alter_column(
        "sector_flow_recon",
        "median_rel_diff",
        existing_type=sa.Numeric(7, 4),
        type_=sa.Numeric(12, 4),
        existing_nullable=True,
    )


def downgrade() -> None:
    # 回退时先截断到旧精度（超出 999.9999 的值会被 database 拒绝，故显式截断）。
    op.execute(
        "update sector_flow_recon"
        " set max_rel_diff = least(max_rel_diff, 999.9999),"
        "     median_rel_diff = least(median_rel_diff, 999.9999)"
        " where max_rel_diff > 999.9999 or median_rel_diff > 999.9999"
    )
    op.alter_column(
        "sector_flow_recon",
        "max_rel_diff",
        existing_type=sa.Numeric(12, 4),
        type_=sa.Numeric(7, 4),
        existing_nullable=True,
    )
    op.alter_column(
        "sector_flow_recon",
        "median_rel_diff",
        existing_type=sa.Numeric(12, 4),
        type_=sa.Numeric(7, 4),
        existing_nullable=True,
    )
