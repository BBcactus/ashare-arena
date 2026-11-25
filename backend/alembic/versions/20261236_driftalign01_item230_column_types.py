"""item 230 漂移对齐：两列 user_id 升 BigInteger + 两块比例收窄到 Numeric(7,4)

`alembic check` 里 4 项「会碰数据」的漂移（声明侧本来就写成 BigInteger / RATIO(7,4)，
库停在旧类型）。存量数据已实测，安全：

- `playbook.user_id`：integer → bigint（32 行，非空 23，max=101，无 >2^31-1 的行）
- `role.user_id`：integer → bigint（24 行，全为 NULL）
- `sector_flow_recon.max_rel_diff` / `median_rel_diff`：numeric(18,10) → numeric(7,4)
  （6 行，max abs=0.7378，有效小数超过 4 位的行 = 0）

**锁与重写**：PostgreSQL 的 `int4→int8` 和 `numeric(18,10)→(7,4)` 都不是原地改目录，
而是**重写整表并持 ACCESS EXCLUSIVE 锁**。这三张表当前只有 32 / 24 / 6 行，重写是
毫秒级；但语义上仍是一把短时排他锁，部署时避开盘中写入高峰。

Reverse：`downgrade()` 改回 int4 / numeric(18,10)。bigint→int4 在存量值都落在 int4
范围内时无损（上面已核过）。

Revision ID: 20261236_driftalign01
Revises: 20261235_sysprompt01
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "20261236_driftalign01"
down_revision: str | None = "20261235_sysprompt01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("playbook", "user_id", type_=sa.BigInteger(), existing_nullable=True)
    op.alter_column("role", "user_id", type_=sa.BigInteger(), existing_nullable=True)
    op.alter_column(
        "sector_flow_recon",
        "max_rel_diff",
        type_=sa.Numeric(7, 4),
        existing_nullable=True,
    )
    op.alter_column(
        "sector_flow_recon",
        "median_rel_diff",
        type_=sa.Numeric(7, 4),
        existing_nullable=True,
    )


def downgrade() -> None:
    op.alter_column(
        "sector_flow_recon",
        "median_rel_diff",
        type_=sa.Numeric(18, 10),
        existing_nullable=True,
    )
    op.alter_column(
        "sector_flow_recon",
        "max_rel_diff",
        type_=sa.Numeric(18, 10),
        existing_nullable=True,
    )
    op.alter_column("role", "user_id", type_=sa.Integer(), existing_nullable=True)
    op.alter_column("playbook", "user_id", type_=sa.Integer(), existing_nullable=True)
