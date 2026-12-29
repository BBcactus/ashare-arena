"""Market source catalog materialization (P1 合一源注册表).

代码目录 `app/marketdata/domain/source_catalog.py` 是事实源；这两张表只物化运行期
可调项（enabled / priority）与展示口径（equivalence / limitations），由启动 seed
`app/marketdata/infrastructure/source_catalog_seed.py` 写入。

迁移只建表、不写数据、不导入 app 代码：
- `market_source`：源级开关与优先级；
- `market_source_capability`：源 × 能力，`(source, capability)` 主键，FK 级联删除源。
  部分索引 `ix_msc_cap_priority` 只覆盖启用行，P2 按能力取有序源时走它。
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261259_market_source_catalog"
down_revision = "20261258_leaderboard_snapshot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "market_source",
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="100"),
        sa.Column("notes", sa.Text(), nullable=True),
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
        sa.PrimaryKeyConstraint("name", name="pk_market_source"),
    )
    op.create_table(
        "market_source_capability",
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("capability", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="100"),
        sa.Column(
            "equivalence", sa.Text(), nullable=False, server_default=sa.text("'exact'")
        ),
        sa.Column(
            "limitations",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["source"],
            ["market_source.name"],
            name="fk_market_source_capability_source_market_source",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "equivalence IN ('exact', 'partial', 'derived')",
            name="equivalence",
        ),
        sa.PrimaryKeyConstraint("source", "capability", name="pk_market_source_capability"),
    )
    op.create_index(
        "ix_msc_cap_priority",
        "market_source_capability",
        ["capability", "priority"],
        postgresql_where=sa.text("enabled"),
    )


def downgrade() -> None:
    op.drop_index("ix_msc_cap_priority", table_name="market_source_capability")
    op.drop_table("market_source_capability")
    op.drop_table("market_source")
