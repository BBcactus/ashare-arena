"""oms_order 旧单记录被哪张新单替换（执行链 S3 改单 replace）。

`replaces_order_id` 在新单上指回旧单；本列反向挂在旧单上（`replaced_by_order_id`
= 新单 id），让 `order_query`/对账不用反查就能看出「这张已撤单被谁改掉了」。
普通撤单/废单保持 NULL。
"""
import sqlalchemy as sa

from alembic import op

revision = "20261291_order_replaced_by"
down_revision = "20261290_order_skip_visibility"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "oms_order",
        sa.Column("replaced_by_order_id", sa.BigInteger(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("oms_order", "replaced_by_order_id")
