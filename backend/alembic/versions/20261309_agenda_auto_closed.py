"""议程系统自动收尾标记（item 622 复核缺陷 2）。

`agenda_item.auto_closed_at`（可空）：系统自动把议程置 `done`（超窗停止普通逾期提醒 /
静音 / 撤权 / 承诺缺失）时落时刻；非 NULL 的行不是 agent 显式 `agenda_done` 完成声明，
核验证据组装不再把它当自述完成（普通承诺才能被后台核验判 missed 并通知 owner）。
历史行保持 NULL（不覆盖历史）；显式 `agenda_done`（带或不带 `result_note_id`）仍为 NULL。

Revision ID: 20261309_agenda_auto_closed
Revises: 20261308_bridge_local_state
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261309_agenda_auto_closed"
down_revision = "20261308_bridge_local_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agenda_item",
        sa.Column(
            "auto_closed_at", postgresql.TIMESTAMP(timezone=True), nullable=True
        ),
    )


def downgrade() -> None:
    op.drop_column("agenda_item", "auto_closed_at")
