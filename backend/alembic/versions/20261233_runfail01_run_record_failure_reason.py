"""run_record 加 `failure_reason`：失败原因事后可查（item 215）。

为什么单独一列而不是塞进 `outcome`：`outcome` 是 `wake.done` 的业务结论
（acted/noop/blocked/partial），是枚举、被统计口径复用；失败原因是一段自由文本
（CLI 退出码、上游错误、超时判据）。混用会让「结果分布」里混进一堆不入枚举的值。

可空、无默认值：历史行没有原因就是 NULL，不假装「原因=空串」。`FailWake` 与
`ReapTimeouts` 两条收尾路径写入；`CompleteWake` 不写（blocked 不是失败）。

Revision ID: 20261233_runfail01
Revises: 20261232_limitqueue01
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261233_runfail01"
down_revision = "20261232_limitqueue01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("run_record", sa.Column("failure_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("run_record", "failure_reason")
