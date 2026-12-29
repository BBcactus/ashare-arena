"""每日板块成分快照与独立的本地水位历史。旧成分不倒填历史。"""

import sqlalchemy as sa

from alembic import op

revision = "20261266_sector_member_history"
down_revision = "20261265_watch_execution_merge"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "sector_member_snapshot_batch",
        sa.Column("board_code", sa.Text(), primary_key=True),
        sa.Column("snapshot_date", sa.Date(), primary_key=True),
        sa.Column("board_name", sa.Text()),
        sa.Column("kind", sa.Text()),
        sa.Column("member_count", sa.Integer(), nullable=False),
        sa.Column("expected_boards", sa.Integer(), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
    )
    op.create_table(
        "sector_member_snapshot",
        sa.Column("board_code", sa.Text(), primary_key=True),
        sa.Column("snapshot_date", sa.Date(), primary_key=True),
        sa.Column("code", sa.Text(), primary_key=True),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["board_code", "snapshot_date"],
            [
                "sector_member_snapshot_batch.board_code",
                "sector_member_snapshot_batch.snapshot_date",
            ],
            ondelete="CASCADE",
        ),
    )
    op.create_table(
        "sector_daily_local",
        sa.Column("board_code", sa.Text(), primary_key=True),
        sa.Column("trade_date", sa.Date(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("board_name", sa.Text()),
        sa.Column("amount", sa.Numeric(18, 2)),
        sa.Column("share", sa.Numeric(7, 4)),
        sa.Column("member_count", sa.Integer(), nullable=False),
        sa.Column("priced_count", sa.Integer(), nullable=False),
        sa.Column("universe_complete", sa.Boolean(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_sector_daily_local_date_kind", "sector_daily_local", ["trade_date", "kind"])


def downgrade():
    op.drop_table("sector_daily_local")
    op.drop_table("sector_member_snapshot")
    op.drop_table("sector_member_snapshot_batch")
