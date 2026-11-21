"""账户与 agent 分开管理（账户命名 / 归档 / 一账户一 agent）

Revision ID: 20261122_acctmgmt01
Revises: 20261122_chatui01
Create Date: 2026-11-21 19:05:00.000000

口径（用户 2026-11-21 定）：
- agent 与股票账户**单独管理**：agent 可绑 0..n 个账户，账户可绑 0 或 1 个 agent；
- 账户必须能起名（列表与详情页要认得出是哪个），所以 `capital_account.name`；
- 有交易记录的账户只能归档不能删除，所以 `capital_account.archived_at`；
- 「一账户最多一个 agent」靠**部分唯一索引**兜底（应用层先给友好报错，并发下由索引挡）。

迁移前必须先清理历史数据：此前允许「多 agent 共用一个账户」，直接建唯一索引会失败。
清理规则：同一账户保 `is_default` 的那条，其次 `created_at` 最早的那条，其余软撤销。
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261122_acctmgmt01"
down_revision: str | None = "20261122_chatui01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # -- capital_account：名字 + 归档 ----------------------------------------
    op.add_column("capital_account", sa.Column("name", sa.Text(), nullable=True))
    # 历史账户统一给个能认的名字，再收紧成 NOT NULL
    op.execute("UPDATE capital_account SET name = '账户 #' || id WHERE name IS NULL")
    op.alter_column("capital_account", "name", nullable=False)
    op.add_column(
        "capital_account", sa.Column("archived_at", sa.DateTime(timezone=True))
    )
    op.create_index(
        "ix_capital_account_principal_archived",
        "capital_account",
        ["principal_id", "archived_at"],
        unique=False,
    )

    # -- 清理「多 agent 共用一个账户」的历史绑定 ------------------------------
    # 优先级：is_default 优先 → created_at 早的优先 → id 小的优先
    op.execute(
        """
        UPDATE agent_account_binding AS b
        SET revoked_at = now()
        WHERE b.revoked_at IS NULL
          AND b.id NOT IN (
              SELECT DISTINCT ON (account_id) id
              FROM agent_account_binding
              WHERE revoked_at IS NULL
              ORDER BY account_id, is_default DESC, created_at ASC, id ASC
          )
        """
    )

    # -- 一账户一 agent（部分唯一索引）--------------------------------------
    op.create_index(
        "uq_agent_account_binding_account_active",
        "agent_account_binding",
        ["account_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_agent_account_binding_account_active",
        table_name="agent_account_binding",
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.drop_index(
        "ix_capital_account_principal_archived", table_name="capital_account"
    )
    op.drop_column("capital_account", "archived_at")
    op.drop_column("capital_account", "name")
