"""strategy role / playbook 增加 brief（5 区块长文本说明）

owner 已拍板（item 37）：角色/打法的长文本说明用固定 5 区块形态
（persona / buy_logic / sell_logic / risk_discipline / notes）。brief 是**软指导**，
不参与风控校验、不改 mandate 硬约束语义；空值存 NULL。

Revision ID: 20261129_brief01
Revises: 20261128_role_playbook01
Create Date: 2026-11-22 18:55:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261129_brief01"
down_revision: str | None = "20261128_role_playbook01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "playbook",
        sa.Column("brief", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "role",
        sa.Column("brief", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("role", "brief")
    op.drop_column("playbook", "brief")
