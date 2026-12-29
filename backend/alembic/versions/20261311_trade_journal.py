"""交易日志、事后复盘与版本化打法账本（item 634 学习底座）。

三张新表（`docs/data-model.md` §9 / `docs/trade-journal.md`）：

- `playbook_version`：打法（strategy playbook）的版本快照，**只追加、不原地覆盖**。
  旧版保留可追溯；`playbook` 表仍保留当前版本（version 自增），本表按
  `(playbook_key, version)` 唯一。升级时把现有 playbook 的当前版本回填为一条快照
  （change_reason 为空表示历史基线）。
- `trade_journal`：**决策当时视角**的结构化交易日志（买入/卖出/持有/观望的当时理由、
  打法版本/setup、市场特征快照、假设、失效条件、计划仓位、风险点）。成交价/数量/费用/
  盈亏不存这里，统一从订单/成交/持仓事实读取。
- `trade_journal_review`：**事后视角**的复盘（结论/错误类型/教训标签 + 服务端计算并
  保存的反事实快照），每条日志最多一条复盘，与 `trade_journal` 分表存放，避免把事后
  信息混进决策当时记录。

Revision ID: 20261311_trade_journal
Revises: 20261310_capability_upgrade
Create Date: 2026-12-24
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261311_trade_journal"
down_revision = "20261310_capability_upgrade"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "playbook_version",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("playbook_key", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("template", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("change_reason", sa.Text(), nullable=True),
        sa.Column(
            "effective_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("playbook_key", "version", name="uq_playbook_version_key_version"),
    )
    op.create_index("ix_playbook_version_playbook_key", "playbook_version", ["playbook_key"])

    # 现有 playbook 的当前版本回填为一条历史基线（历史变更无法追溯，change_reason 留空）。
    op.execute(
        """
        INSERT INTO playbook_version
            (playbook_key, version, name, template, description, change_reason,
             effective_at, created_by, created_at)
        SELECT key, version, name, template, description, NULL, updated_at, NULL, now()
        FROM playbook
        """
    )

    op.create_table(
        "trade_journal",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("account_id", sa.Uuid(), nullable=True),
        sa.Column("decision", sa.Text(), nullable=False),
        sa.Column("code", sa.Text(), nullable=True),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("sector", sa.Text(), nullable=True),
        sa.Column("playbook_key", sa.Text(), nullable=True),
        sa.Column("playbook_version", sa.Integer(), nullable=True),
        sa.Column("setup", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("hypothesis", sa.Text(), nullable=True),
        sa.Column("invalidation", sa.Text(), nullable=True),
        sa.Column("plan_position_pct", sa.Numeric(6, 2), nullable=True),
        sa.Column("risk_points", sa.Text(), nullable=True),
        sa.Column(
            "market_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text('\'{"status": "unknown"}\'::jsonb'),
            nullable=False,
        ),
        sa.Column("decision_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("order_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_trade_journal_agent_id", "trade_journal", ["agent_id"])
    op.create_index("ix_trade_journal_order_id", "trade_journal", ["order_id"])
    op.create_index("ix_trade_journal_code", "trade_journal", ["code"])
    op.create_index("ix_trade_journal_playbook_key", "trade_journal", ["playbook_key"])

    op.create_table(
        "trade_journal_review",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("journal_id", sa.BigInteger(), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("verdict", sa.Text(), nullable=False),
        sa.Column("error_type", sa.Text(), nullable=True),
        sa.Column("lessons", sa.Text(), nullable=True),
        sa.Column(
            "tags",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("horizon_days", sa.Integer(), server_default=sa.text("5"), nullable=False),
        sa.Column(
            "counterfactual",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("reviewed_by", sa.Text(), nullable=True),
        sa.Column(
            "reviewed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["journal_id"], ["trade_journal.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("journal_id", name="uq_trade_journal_review_journal_id"),
    )
    op.create_index("ix_trade_journal_review_agent_id", "trade_journal_review", ["agent_id"])


def downgrade() -> None:
    op.drop_index("ix_trade_journal_review_agent_id", table_name="trade_journal_review")
    op.drop_table("trade_journal_review")
    op.drop_index("ix_trade_journal_playbook_key", table_name="trade_journal")
    op.drop_index("ix_trade_journal_code", table_name="trade_journal")
    op.drop_index("ix_trade_journal_order_id", table_name="trade_journal")
    op.drop_index("ix_trade_journal_agent_id", table_name="trade_journal")
    op.drop_table("trade_journal")
    op.drop_index("ix_playbook_version_playbook_key", table_name="playbook_version")
    op.drop_table("playbook_version")
