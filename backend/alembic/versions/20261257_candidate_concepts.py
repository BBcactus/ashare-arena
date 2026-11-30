"""Candidate pool: concept resonance (v5 scoring).

`candidates` 原来只有行业（`sector` / `sector_zt`）。v5 把板块 22 分拆成概念 14 + 行业 8，
这里补三列：

- `concept` / `concept_zt`：该票当日最强概念及其涨停家数（列表页直接读，不用解 JSONB）；
- `concepts`：最多 3 个命中概念 `[{board_code, board_name, hits}]`，给详情页 chips 用。

老行保持默认值（0 / 空数组），`engine_version='v3'` 可区分，历史数据不重算。
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261257_candidate_concepts"
down_revision = "20261256_agent_config_request"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("candidates", sa.Column("concept", sa.Text(), nullable=True))
    op.add_column(
        "candidates",
        sa.Column("concept_zt", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "candidates",
        sa.Column(
            "concepts",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("candidates", "concepts")
    op.drop_column("candidates", "concept_zt")
    op.drop_column("candidates", "concept")
