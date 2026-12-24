"""平台能力升级记录（skill / listener）：`agent_capability_upgrade` 表。

为每个 agent 记录 `skill` 与 `listener` 两个组件真实观察到的版本变化：
`from_version`（NULL = 首次观测基线，不算升级）、`to_version`、`observed_at`；
`claimed_run_id` / `claimed_at` / `delivered_at` 是「给受影响 agent 的下一次正常唤醒
附一次告知，成功收尾才标已送达」的投递账（失败/取消/超时保持未送达，下次再补）。

索引：
- `uq_agent_capability_upgrade_baseline`：每 (agent, component) 最多一行基线（from IS NULL）；
- `uq_agent_capability_upgrade_change`：同一 (agent, component, from, to) 只记一次变化，
  并发/多 listener 重复心跳不制造抖动记录（含回滚的重复观察也只记一次）；
- `ix_agent_capability_upgrade_agent_time`：只读列表与待告知认领按 agent 查。

不存本机路径/环境变量/密钥/文件时间；没有历史数据需要回填（新表空表）。

Revision ID: 20261310_capability_upgrade
Revises: 20261309_agenda_auto_closed
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261310_capability_upgrade"
down_revision = "20261310_quote_partitions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_capability_upgrade",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("agent_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("component", sa.Text(), nullable=False),
        sa.Column("from_version", sa.Text(), nullable=True),
        sa.Column("to_version", sa.Text(), nullable=False),
        sa.Column("observed_at", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("source", sa.Text(), nullable=True),
        sa.Column("claimed_run_id", sa.BigInteger(), nullable=True),
        sa.Column("claimed_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("delivered_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "component IN ('skill', 'listener')",
            name="ck_agent_capability_upgrade_component",
        ),
        sa.CheckConstraint(
            "from_version IS NULL OR from_version <> to_version",
            name="ck_agent_capability_upgrade_changed",
        ),
    )
    op.create_index(
        "ix_agent_capability_upgrade_agent_time",
        "agent_capability_upgrade",
        ["agent_id", "observed_at", "id"],
    )
    op.create_index(
        "uq_agent_capability_upgrade_baseline",
        "agent_capability_upgrade",
        ["agent_id", "component"],
        unique=True,
        postgresql_where=sa.text("from_version IS NULL"),
    )
    op.create_index(
        "uq_agent_capability_upgrade_change",
        "agent_capability_upgrade",
        ["agent_id", "component", "from_version", "to_version"],
        unique=True,
        postgresql_where=sa.text("from_version IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_agent_capability_upgrade_change",
        table_name="agent_capability_upgrade",
    )
    op.drop_index(
        "uq_agent_capability_upgrade_baseline",
        table_name="agent_capability_upgrade",
    )
    op.drop_index(
        "ix_agent_capability_upgrade_agent_time",
        table_name="agent_capability_upgrade",
    )
    op.drop_table("agent_capability_upgrade")
