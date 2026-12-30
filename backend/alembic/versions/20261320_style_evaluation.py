"""风格指纹与角色评估（自主成长 Phase 3）。

新增两张 additive 表：

- ``agent_style_snapshot``：agent 在评估窗口内的风格指纹快照（唯一键
  ``(agent_id, trade_date, window_days)``，重复计算 upsert）。
- ``mentor_benchmark_profile``：龙虎榜席位 → 导师别名与特征分布的映射数据集，
  记录来源、置信度、覆盖区间与版本；允许空表，低置信/未映射不输出数值相似度。

不插入任何未经校准的真实个人席位映射（避免伪造导师归属）；数据团队完成校准后
再写入该表。表内均不建跨域外键（与 ``risk_breaker.agent_id`` 同口径）。

Revision ID: 20261320_style_evaluation
Revises: 20261319_role_cards_templates
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261320_style_evaluation"
down_revision = "20261319_role_cards_templates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_style_snapshot",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("window_days", sa.Integer(), server_default=text("20"), nullable=False),
        sa.Column("window_start", sa.Date(), nullable=False),
        sa.Column("window_end", sa.Date(), nullable=False),
        sa.Column("sample_size", sa.Integer(), server_default=text("0"), nullable=False),
        sa.Column(
            "metrics",
            postgresql.JSONB(),
            server_default=text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "style_vector",
            postgresql.JSONB(),
            server_default=text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "declared_style",
            postgresql.JSONB(),
            server_default=text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("self_consistency", sa.Float(), nullable=True),
        sa.Column("stability", sa.Float(), nullable=True),
        sa.Column("differentiation", sa.Float(), nullable=True),
        sa.Column("confidence", sa.Float(), server_default=text("0"), nullable=False),
        sa.Column(
            "mode",
            sa.String(length=32),
            server_default=text("'incubating'"),
            nullable=False,
        ),
        sa.Column(
            "evaluation_status",
            sa.String(length=32),
            server_default=text("'incubating'"),
            nullable=False,
        ),
        sa.Column("mentor_alias", sa.Text(), nullable=True),
        sa.Column("mentor_similarity", sa.Float(), nullable=True),
        sa.Column(
            "similarity_status",
            sa.Text(),
            server_default=text("'unmapped'"),
            nullable=False,
        ),
        sa.Column(
            "notes",
            postgresql.JSONB(),
            server_default=text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "agent_id",
            "trade_date",
            "window_days",
            name="uq_agent_style_snapshot_agent_date_window",
        ),
    )
    op.create_index(
        "ix_agent_style_snapshot_agent_date",
        "agent_style_snapshot",
        ["agent_id", "trade_date"],
    )
    op.create_index("ix_agent_style_snapshot_date", "agent_style_snapshot", ["trade_date"])

    op.create_table(
        "mentor_benchmark_profile",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("seat_code", sa.Text(), nullable=True),
        sa.Column("seat_name", sa.Text(), nullable=True),
        sa.Column("mentor_alias", sa.Text(), nullable=True),
        sa.Column(
            "style_tags",
            postgresql.JSONB(),
            server_default=text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "feature_distribution",
            postgresql.JSONB(),
            server_default=text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("source", sa.Text(), server_default=text("''"), nullable=False),
        sa.Column("confidence", sa.Float(), server_default=text("0"), nullable=False),
        sa.Column("coverage_start", sa.Date(), nullable=True),
        sa.Column("coverage_end", sa.Date(), nullable=True),
        sa.Column("version", sa.Integer(), server_default=text("1"), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=text("true"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "seat_code",
            "mentor_alias",
            "version",
            name="uq_mentor_benchmark_profile_seat_alias_version",
        ),
    )
    op.create_index(
        "ix_mentor_benchmark_profile_alias", "mentor_benchmark_profile", ["mentor_alias"]
    )
    op.create_index(
        "ix_mentor_benchmark_profile_seat", "mentor_benchmark_profile", ["seat_code"]
    )


def downgrade() -> None:
    op.drop_index("ix_mentor_benchmark_profile_seat", table_name="mentor_benchmark_profile")
    op.drop_index("ix_mentor_benchmark_profile_alias", table_name="mentor_benchmark_profile")
    op.drop_table("mentor_benchmark_profile")
    op.drop_index("ix_agent_style_snapshot_date", table_name="agent_style_snapshot")
    op.drop_index("ix_agent_style_snapshot_agent_date", table_name="agent_style_snapshot")
    op.drop_table("agent_style_snapshot")
