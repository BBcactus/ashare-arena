"""声明式盘中策略规则三表（item 637 S1：`strategy_rule` / `strategy_rule_version` / `strategy_account_switch`）。

- `strategy_rule`：规则聚合根（稳定 `rule_key`、绑定账户/agent/归属用户、当前版本状态镜像）。
- `strategy_rule_version`：不可变版本行（`draft` 可空 spec；`validated` 起 `spec_hash` 非空且
  spec 不再可改）；`trial_budget_id` 校验成功时钉住（FK SET NULL，无环依赖）。
- `strategy_account_switch`：账户级止血开关（无 FK，同 `trial_budget.account_id` 口径）。
  `created_by_type` 只允许 owner/agent（不含 admin：管理员对规则只读）。

Revision ID: 20261314_strategy_rules
Revises: 20261313_trial_fills
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261314_strategy_rules"
down_revision = "20261313_trial_fills"
branch_labels = None
depends_on = None

_STATUSES = (
    "'draft', 'validated', 'replay_checked', 'shadow', 'active', "
    "'paused', 'standby', 'auto_stopped', 'retired'"
)


def upgrade() -> None:
    op.create_table(
        "strategy_rule",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("rule_key", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("created_by_type", sa.Text(), nullable=False),
        sa.Column("created_by_actor_id", sa.Text(), nullable=False),
        sa.Column(
            "current_version", sa.Integer(), server_default=sa.text("1"), nullable=False
        ),
        sa.Column(
            "status", sa.Text(), server_default=sa.text("'draft'"), nullable=False
        ),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.UniqueConstraint("rule_key", name="uq_strategy_rule_rule_key"),
        sa.CheckConstraint(
            r"rule_key ~ '^[a-z0-9][a-z0-9_-]{2,39}$'",
            name="ck_strategy_rule_rule_key_format",
        ),
        sa.CheckConstraint(
            "created_by_type IN ('owner', 'agent')",
            name="ck_strategy_rule_created_by_type",
        ),
        sa.CheckConstraint(f"status IN ({_STATUSES})", name="ck_strategy_rule_status"),
    )
    op.create_index(
        "ix_strategy_rule_account_status",
        "strategy_rule",
        ["account_id", "status"],
    )
    op.create_index("ix_strategy_rule_agent_id", "strategy_rule", ["agent_id"])
    op.create_index("ix_strategy_rule_user_id", "strategy_rule", ["user_id"])

    op.create_table(
        "strategy_rule_version",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("rule_id", sa.BigInteger(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "status", sa.Text(), server_default=sa.text("'draft'"), nullable=False
        ),
        sa.Column("spec", JSONB(), nullable=True),
        sa.Column("spec_hash", sa.Text(), nullable=True),
        sa.Column("validate_report", JSONB(), nullable=True),
        sa.Column("replay_gate_id", sa.BigInteger(), nullable=True),
        sa.Column("trial_budget_id", sa.BigInteger(), nullable=True),
        sa.Column("playbook_key", sa.Text(), nullable=True),
        sa.Column("playbook_version", sa.Integer(), nullable=True),
        sa.Column("auto_stop_reason", sa.Text(), nullable=True),
        sa.Column("auto_stop_detail", JSONB(), nullable=True),
        sa.Column("validated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("auto_stopped_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.ForeignKeyConstraint(
            ["rule_id"], ["strategy_rule.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["trial_budget_id"], ["trial_budget.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("rule_id", "version", name="uq_strategy_rule_version"),
        sa.CheckConstraint(
            "version >= 1", name="ck_strategy_rule_version_positive"
        ),
        sa.CheckConstraint(
            f"status IN ({_STATUSES})", name="ck_strategy_rule_version_status"
        ),
    )
    op.create_index(
        "ix_strategy_rule_version_status", "strategy_rule_version", ["status"]
    )
    op.create_index(
        "ix_strategy_rule_version_trial_budget_id",
        "strategy_rule_version",
        ["trial_budget_id"],
    )

    op.create_table(
        "strategy_account_switch",
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column(
            "enabled",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("by_type", sa.Text(), nullable=False),
        sa.Column("by_actor_id", sa.Text(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("account_id"),
        sa.CheckConstraint(
            "by_type IN ('owner', 'admin')",
            name="ck_strategy_account_switch_by_type",
        ),
    )


def downgrade() -> None:
    op.drop_table("strategy_account_switch")
    op.drop_index(
        "ix_strategy_rule_version_trial_budget_id", table_name="strategy_rule_version"
    )
    op.drop_index("ix_strategy_rule_version_status", table_name="strategy_rule_version")
    op.drop_table("strategy_rule_version")
    op.drop_index("ix_strategy_rule_user_id", table_name="strategy_rule")
    op.drop_index("ix_strategy_rule_agent_id", table_name="strategy_rule")
    op.drop_index("ix_strategy_rule_account_status", table_name="strategy_rule")
    op.drop_table("strategy_rule")
