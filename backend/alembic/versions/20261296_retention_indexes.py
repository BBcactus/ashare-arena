"""保留期清理配套索引（数据一致性 P2-4）：event_delivery / sector_member_snapshot。

- `ix_event_delivery_status_updated (status, updated_at)`：`event-delivery-purge`
  按终态 + 过期时间找批删候选。
- `ix_sector_member_snapshot_date (snapshot_date, board_code)`：按日期整日删过期
  快照；前导列同时服务 `max(snapshot_date)` 一类的 as-of 筛选（审计 P3-11）。
- `ix_sector_member_snapshot_batch_date (snapshot_date)`：取待清理的 snapshot_date。

新索引在交易日大表上可能阻塞写入，建索引用 CONCURRENTLY（runbook 见
`docs/deployment.md` §四·补 §6）；降级按普通 DROP INDEX 回收即可。

Revision ID: 20261296_retention_indexes
Revises: 20261295_cred_version_split
"""
from __future__ import annotations

from alembic import op

revision = "20261296_retention_indexes"
down_revision = "20261295_cred_version_split"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_event_delivery_status_updated",
            "event_delivery",
            ["status", "updated_at"],
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_sector_member_snapshot_date",
            "sector_member_snapshot",
            ["snapshot_date", "board_code"],
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_sector_member_snapshot_batch_date",
            "sector_member_snapshot_batch",
            ["snapshot_date"],
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    op.drop_index(
        "ix_sector_member_snapshot_batch_date",
        table_name="sector_member_snapshot_batch",
    )
    op.drop_index("ix_sector_member_snapshot_date", table_name="sector_member_snapshot")
    op.drop_index("ix_event_delivery_status_updated", table_name="event_delivery")
