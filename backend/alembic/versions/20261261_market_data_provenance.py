"""Market data provenance: nullable `source` on 17 collected tables (P3.1).

Design: docs/design/marketdata-multisource-architecture.md §6.1 / §6.5.

Only adds nullable columns. Existing rows keep `source = NULL` on purpose: an
old row's true source is unknown, and backfilling it would invent provenance.
Use `scripts/backfill_source_provenance.py` if a deployment explicitly decides
to label a known window.
"""
import sqlalchemy as sa

from alembic import op

revision = "20261261_market_data_provenance"
down_revision = "20261260_market_source_health"
branch_labels = None
depends_on = None

#: §6.1 列出的 17 张采集表。
PROVENANCE_TABLES = (
    "kline_daily",
    "index_kline",
    "quote_tick",
    "quote_book",
    "zt_pool",
    "zb_pool",
    "dt_pool",
    "auction_daily",
    "sector_daily",
    "sector_member",
    "stock_flow",
    "lhb_record",
    "lhb_seat",
    "margin_trade_daily",
    "pool_flow",
    "overseas_kline",
    "emotion_daily",
)


def upgrade() -> None:
    for table in PROVENANCE_TABLES:
        op.add_column(table, sa.Column("source", sa.Text(), nullable=True))


def downgrade() -> None:
    for table in reversed(PROVENANCE_TABLES):
        op.drop_column(table, "source")
