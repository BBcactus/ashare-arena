"""自主机制补全：周度承诺周几列 + 议程逾期提醒计数/时刻（item 583）。

- `agent_commitment.cadence_weekday`：仅 `cadence=weekly` 使用（ISO 1=周一…7=周日），
  可空 + 命名 CHECK 约束；旧行保持 NULL，不改变 once/every_trading_day 语义。
- `agenda_item.overdue_reminder_count`（默认 0）+ `last_overdue_reminded_at`：
  逾期再提醒的节流/上限与审计状态，旧行默认 0/NULL。
- 全部为向后兼容的可空列或带默认值列，无数据回填。

Revision ID: 20261307_agent_autonomy
Revises: 20261306_model_catalog_preload
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261307_agent_autonomy"
down_revision = "20261306_model_catalog_preload"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_commitment",
        sa.Column("cadence_weekday", sa.SmallInteger(), nullable=True),
    )
    op.create_check_constraint(
        "cadence_weekday",
        "agent_commitment",
        "cadence_weekday IS NULL OR (cadence_weekday BETWEEN 1 AND 7)",
    )
    op.add_column(
        "agenda_item",
        sa.Column(
            "overdue_reminder_count",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "agenda_item",
        sa.Column(
            "last_overdue_reminded_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("agenda_item", "last_overdue_reminded_at")
    op.drop_column("agenda_item", "overdue_reminder_count")
    op.drop_constraint(
        "cadence_weekday",
        "agent_commitment",
        type_="check",
    )
    op.drop_column("agent_commitment", "cadence_weekday")
