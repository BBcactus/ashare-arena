"""role 增加初始工作区种子与评估契约字段（自主成长 Phase 1）。

- ``seed_files``：角色首次绑定 agent 时的初始工作区文件（路径 → 正文），只补缺失文件；
- ``seed_version``：种子版本（模板演进审计用，升级不覆盖 agent 已改文件）；
- ``mentor_benchmark``：导师/席位基准元数据（外部参照，仅统计参考）；
- ``evaluation_contract``：评估契约（mode / min_sample / window / primary_metric 等）。

全部为增量列，带安全 server_default，存量行行为不变。

Revision ID: 20261318_role_seed_contract
Revises: 20261317_agent_actions_context
Create Date: 2026-12-30
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261318_role_seed_contract"
down_revision = "20261317_agent_actions_context"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "role",
        sa.Column(
            "seed_files",
            postgresql.JSONB(),
            server_default=text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "role",
        sa.Column(
            "seed_version",
            sa.Integer(),
            server_default=text("1"),
            nullable=False,
        ),
    )
    op.add_column(
        "role",
        sa.Column(
            "mentor_benchmark",
            postgresql.JSONB(),
            server_default=text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "role",
        sa.Column(
            "evaluation_contract",
            postgresql.JSONB(),
            server_default=text("'{}'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("role", "evaluation_contract")
    op.drop_column("role", "mentor_benchmark")
    op.drop_column("role", "seed_version")
    op.drop_column("role", "seed_files")
