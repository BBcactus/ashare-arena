"""自主化 A/B 实验（Phase 5）。

Revision ID: 20261322_ab_experiments
Revises: 20261321_contest_ecosystem
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261322_ab_experiments"
down_revision = "20261321_contest_ecosystem"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 按 agent 显式分组：control=旧机制（强制收尾门禁/比赛处方开启），
    # treatment=新自主机制（Phase 1 默认两个开关关闭）；未分配 Agent 走全局 settings。
    op.create_table(
        "autonomy_experiment_assignment",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column(
            "experiment_key",
            sa.Text(),
            server_default=sa.text("'autonomy_v1'"),
            nullable=False,
        ),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("arm", sa.Text(), nullable=False),
        sa.Column(
            "status", sa.Text(), server_default=sa.text("'active'"), nullable=False
        ),
        sa.Column(
            "assigned_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("assigned_by", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("notes", sa.Text(), server_default=sa.text("''"), nullable=False),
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
        sa.PrimaryKeyConstraint("id", name="pk_autonomy_experiment_assignment"),
        sa.UniqueConstraint(
            "experiment_key",
            "agent_id",
            name="uq_autonomy_experiment_assignment_key_agent",
        ),
        sa.CheckConstraint(
            "arm IN ('control', 'treatment')",
            name="ck_autonomy_experiment_assignment_arm",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'inactive')",
            name="ck_autonomy_experiment_assignment_status",
        ),
    )
    op.create_index(
        "ix_autonomy_experiment_assignment_exp_arm",
        "autonomy_experiment_assignment",
        ["experiment_key", "arm"],
    )
    op.create_index(
        "ix_autonomy_experiment_assignment_agent",
        "autonomy_experiment_assignment",
        ["agent_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_autonomy_experiment_assignment_agent",
        table_name="autonomy_experiment_assignment",
    )
    op.drop_index(
        "ix_autonomy_experiment_assignment_exp_arm",
        table_name="autonomy_experiment_assignment",
    )
    op.drop_table("autonomy_experiment_assignment")
