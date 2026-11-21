"""capital_account 比赛账户归属（硬隔离）

Revision ID: 20261124_isolation01
Revises: 20261124_record01
Create Date: 2026-11-24 11:10:00.000000

比赛账户 = `contest_id` 非空；一场比赛一个 agent 一个账户，
`(contest_id, owner_agent_id)` 部分唯一索引兜底。历史 contest_entry 指向的
共享/个人账户不回填（grandfather），见 docs/proposal-contest-isolation.md。
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261124_isolation01"
down_revision: str | None = "20261124_record01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "capital_account", sa.Column("contest_id", sa.BigInteger(), nullable=True)
    )
    op.add_column(
        "capital_account", sa.Column("owner_agent_id", sa.BigInteger(), nullable=True)
    )
    op.create_index(
        "ix_capital_account_contest", "capital_account", ["contest_id"]
    )
    op.create_index(
        "uq_capital_account_contest_agent",
        "capital_account",
        ["contest_id", "owner_agent_id"],
        unique=True,
        postgresql_where=sa.text("contest_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_capital_account_contest_agent", table_name="capital_account")
    op.drop_index("ix_capital_account_contest", table_name="capital_account")
    op.drop_column("capital_account", "owner_agent_id")
    op.drop_column("capital_account", "contest_id")
