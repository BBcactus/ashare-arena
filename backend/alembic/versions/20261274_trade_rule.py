"""agent 自设交易规则 `trade_rule`（自主进化 Phase 2 · 片 B）。

一条行 = 一个 agent 的**一条硬约束**（类型 + 结构化参数），下单前由 `place_order`
确定性检查、命中即拒。规则归 agent 自己：`agent_id` 是逻辑归属，不加跨域外键
（trading 不依赖 identity 的表结构），归属校验在仓储/用例里做。

同 agent 同类型只允许一条（改参数 = 先删再加），`enabled` 留给 owner 管理端启停。

Revision ID: 20261274_trade_rule
Revises: 20261273_agent_web_scope
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261274_trade_rule"
down_revision = "20261273_agent_web_scope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "trade_rule",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("rule_type", sa.Text(), nullable=False),
        sa.Column(
            "params", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column("source", sa.Text(), nullable=False, server_default=sa.text("'agent'")),
        sa.Column("note", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("agent_id", "rule_type", name="uq_trade_rule_agent_type"),
    )
    op.create_index(
        "ix_trade_rule_agent_enabled", "trade_rule", ["agent_id", "enabled"]
    )


def downgrade() -> None:
    op.drop_index("ix_trade_rule_agent_enabled", table_name="trade_rule")
    op.drop_table("trade_rule")
