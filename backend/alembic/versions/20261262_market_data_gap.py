"""Market data gap table (P3.3 failure visibility).

One row per `(trade_date, data_point, code, source)`; a repeated failure bumps
`attempts` and `last_seen_at`, a successful collection sets `resolved_at`.
Only scheduled collection points are recorded (design §6.2 / decision D3):
realtime read failures update source health, not this table.

The migration only creates the table and its partial index; no app imports and
no backfill.
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261262_market_data_gap"
down_revision = "20261261_market_data_provenance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "market_data_gap",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("data_point", sa.Text(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("source", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("error_type", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("detail", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "trace_id", sa.Text(), nullable=False, server_default=sa.text("''")
        ),
        sa.UniqueConstraint(
            "trade_date",
            "data_point",
            "code",
            "source",
            name="uq_market_data_gap",
        ),
    )
    op.create_index(
        "ix_market_data_gap_open",
        "market_data_gap",
        ["trade_date", "data_point"],
        postgresql_where=sa.text("resolved_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_market_data_gap_open", table_name="market_data_gap")
    op.drop_table("market_data_gap")
