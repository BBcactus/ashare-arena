"""oms_order 加贴板排队状态：涨停/跌停贴板按队列推进（item 209）。

为什么放在 `oms_order` 而不是新建队列表：队列位置是「这一张委托此刻排到哪」的
属性，跟委托同生命周期；新建一张表会让成交事务多一次跨表一致性维护，撤单/废单
还要级联清理。四列都允许 NULL，`queue_ahead IS NULL` 就是「不在队列」，老数据与
排队关闸时都保持 NULL。

`queue_ref_volume` 存的是累计成交量（一天可过亿股），用 BIGINT；封单量与队列
位置用 INT 足够（单票流通股本 < 20 亿股，但保守起见 BIGINT 只给累计量）。

Revision ID: 20261232_limitqueue01
Revises: 20261231_acpreuse01
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261232_limitqueue01"
down_revision = "20261231_acpreuse01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("oms_order", sa.Column("queue_ahead", sa.Integer(), nullable=True))
    op.add_column(
        "oms_order", sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "oms_order", sa.Column("queue_ref_volume", sa.BigInteger(), nullable=True)
    )
    op.add_column(
        "oms_order", sa.Column("queue_ref_seal", sa.Integer(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("oms_order", "queue_ref_seal")
    op.drop_column("oms_order", "queue_ref_volume")
    op.drop_column("oms_order", "queued_at")
    op.drop_column("oms_order", "queue_ahead")
