"""Source health snapshots (P2 source-level health persistence).

One row per `(source, capability)`; the in-process `SourceHealthStore` is the
authority and `SqlSourceHealthRepository.flush()` is the only writer (batched
upsert + immediate write on a status transition, see design §5.1 / risk R4).

The migration only creates the table and its index: no app imports, no data
backfill. A cold start with an empty table means every row is `unknown`, which
routes exactly like P1 (the primary source stays first).
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261260_market_source_health"
down_revision = "20261259_market_source_catalog"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "market_source_health",
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("capability", sa.Text(), nullable=False),
        sa.Column(
            "status", sa.Text(), nullable=False, server_default=sa.text("'unknown'")
        ),
        sa.Column(
            "consecutive_failures", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column(
            "consecutive_successes", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column("latency_ms_ewma", sa.Integer(), nullable=True),
        sa.Column("last_ok_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_kind", sa.Text(), nullable=True),
        sa.Column("cooldown_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_probe_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_switch_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "switches_24h", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column("detail", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["source", "capability"],
            [
                "market_source_capability.source",
                "market_source_capability.capability",
            ],
            name="fk_market_source_health_source_market_source_capability",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "status IN ('ok', 'degraded', 'cooling', 'unknown', 'disabled')",
            name="status",
        ),
        sa.PrimaryKeyConstraint(
            "source", "capability", name="pk_market_source_health"
        ),
    )
    op.create_index(
        "ix_msh_status",
        "market_source_health",
        ["status", "cooldown_until"],
    )


def downgrade() -> None:
    op.drop_index("ix_msh_status", table_name="market_source_health")
    op.drop_table("market_source_health")
