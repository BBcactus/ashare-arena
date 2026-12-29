"""模型目录预检 / listener 主动上报（item 551）：

- `observed_source`：观测来源（`turn_session` / `preflight_session_options`），旧行按
  已有 `observed_at` 回填为 `turn_session`，`observed_at` 新者为准；
- `refresh_requested_at` / `refresh_acked_at`：owner 手动刷新请求的登记与 listener
  心跳确认（请求时间 > 确认时间 = 待处理；服务端限频在应用层做）。

Revision ID: 20261306_model_catalog_preload
Revises: 20261305_agent_model_selection
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261306_model_catalog_preload"
down_revision = "20261305_agent_model_selection"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_model_selection",
        sa.Column(
            "observed_source",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
    )
    op.add_column(
        "agent_model_selection",
        sa.Column("refresh_requested_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "agent_model_selection",
        sa.Column("refresh_acked_at", sa.DateTime(timezone=True), nullable=True),
    )
    # 迁移前只有对话轮握手会写观测：有 observed_at 的旧行来源就是 turn_session。
    op.execute(
        "UPDATE agent_model_selection SET observed_source = 'turn_session' "
        "WHERE observed_at IS NOT NULL AND observed_source = ''"
    )


def downgrade() -> None:
    op.drop_column("agent_model_selection", "refresh_acked_at")
    op.drop_column("agent_model_selection", "refresh_requested_at")
    op.drop_column("agent_model_selection", "observed_source")
