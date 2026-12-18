"""run_record 记录 ACP 实报的上下文窗口快照（used/size/source/time）。

面向 Native ACP（DSH 官方 adapter 实测只发 `usage_update(used,size)`，无分项）：
`context_used/context_size` 仅在 adapter 真上报时写值；未提供保持 NULL，
Admin 显示「未提供」，绝不补 0 或估算。context_source / context_updated_at
带来源与观测时间，避免把不同 adapter/时刻的快照混读。

Revision ID: 20261303_run_context_usage
Revises: 20261302_recon_rel_diff
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261303_run_context_usage"
down_revision = "20261302_recon_rel_diff"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("run_record", sa.Column("context_used", sa.BigInteger(), nullable=True))
    op.add_column("run_record", sa.Column("context_size", sa.BigInteger(), nullable=True))
    op.add_column("run_record", sa.Column("context_source", sa.Text(), nullable=True))
    op.add_column(
        "run_record",
        sa.Column("context_updated_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("run_record", "context_updated_at")
    op.drop_column("run_record", "context_source")
    op.drop_column("run_record", "context_size")
    op.drop_column("run_record", "context_used")
