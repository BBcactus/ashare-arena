"""用户本金池：真钱归用户，账户只能从池子分配

owner 口径：默认给每个用户 100 万本金，自由分配给 agent 账户；一个账户 0–100 万，
最多 5 个活跃个人账户；销户/归档金额回流；用户没本金找管理员充值。

本迁移只建两张新表 + 一个查询索引，不动 `capital_account` 已有数据：
- `user_capital`：一个 user principal 一行，`total_capital` 只增（管理员充值），
  `available_capital` 是池中可用。
- `capital_transfer`：append-only 流水，`kind ∈ allocate|withdraw|refund|admin_grant`，
  `dedupe_key` 部分唯一索引保证重复提交不双记（与 `oms_ledger` 同写法）。

已有账户不回填池余额：历史账户的钱照旧留在账户里，池子按 100 万初始化。这是
有意的取舍（迁移不改历史账务），如需「历史账户占用池额度」由 owner 单独决策后补迁移。

Revision ID: 20261201_capital_pool
Revises: 20261130_preset_roles_16
Create Date: 2026-11-22 20:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261201_capital_pool"
down_revision: str | None = "20261130_preset_roles_16"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "user_capital",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("principal_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "total_capital",
            sa.Numeric(18, 2),
            nullable=False,
            server_default=sa.text("1000000.00"),
        ),
        sa.Column(
            "available_capital",
            sa.Numeric(18, 2),
            nullable=False,
            server_default=sa.text("1000000.00"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("principal_id", name="uq_user_capital_principal"),
    )

    op.create_table(
        "capital_transfer",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("principal_id", sa.BigInteger(), nullable=False),
        sa.Column("account_id", sa.BigInteger(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("pool_balance_after", sa.Numeric(18, 2), nullable=False),
        sa.Column("account_balance_after", sa.Numeric(18, 2), nullable=True),
        sa.Column("note", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("operator", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("dedupe_key", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_capital_transfer_principal_created",
        "capital_transfer",
        ["principal_id", "created_at"],
    )
    op.create_index(
        "ix_capital_transfer_account", "capital_transfer", ["account_id"]
    )
    op.create_index(
        "uq_capital_transfer_dedupe",
        "capital_transfer",
        ["dedupe_key"],
        unique=True,
        postgresql_where=sa.text("dedupe_key IS NOT NULL"),
    )
    # 数活跃个人账户用（最多 5 个的判断）
    op.create_index(
        "ix_capital_account_personal_active",
        "capital_account",
        ["principal_id"],
        postgresql_where=sa.text(
            "archived_at IS NULL AND source = 'personal'"
        ),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_capital_account_personal_active", table_name="capital_account"
    )
    op.drop_index("uq_capital_transfer_dedupe", table_name="capital_transfer")
    op.drop_index("ix_capital_transfer_account", table_name="capital_transfer")
    op.drop_index(
        "ix_capital_transfer_principal_created", table_name="capital_transfer"
    )
    op.drop_table("capital_transfer")
    op.drop_table("user_capital")
