"""role 角色卡模板与自创评估（自主成长 Phase 2）。

- ``template_key``：创建角色时使用的启动包模板 key（apprentice / self_created / hybrid），
  非模板创建 / 存量行为 NULL；角色响应与仓储读写透出。

增量可空列，存量行行为不变。

Revision ID: 20261319_role_cards_templates
Revises: 20261318_role_seed_contract
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261319_role_cards_templates"
down_revision = "20261318_role_seed_contract"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("role", sa.Column("template_key", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("role", "template_key")
