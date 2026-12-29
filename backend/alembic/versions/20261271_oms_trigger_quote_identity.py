"""Record which quote armed a trigger (code / source / prev_close).

2026-12-04 09:26 的串号事故：600459 按 600601 的行情成交。事后查
`oms_order_trigger` 只有 `last_quote_as_of`，答不出「这行情是谁的、谁给的」，
当日又没有 quote_tick 落库，等于无法复原。补三列让触发/成交可复盘。

Revision ID: 20261271_oms_trigger_quote_id
Revises: 20261270_contest_prompt_presets
"""
import sqlalchemy as sa

from alembic import op

revision = "20261271_oms_trigger_quote_id"
down_revision = "20261270_contest_prompt_presets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("oms_order_trigger", sa.Column("last_quote_code", sa.Text()))
    op.add_column("oms_order_trigger", sa.Column("last_quote_source", sa.Text()))
    op.add_column(
        "oms_order_trigger", sa.Column("last_quote_prev_close", sa.Numeric(10, 3))
    )


def downgrade() -> None:
    op.drop_column("oms_order_trigger", "last_quote_prev_close")
    op.drop_column("oms_order_trigger", "last_quote_source")
    op.drop_column("oms_order_trigger", "last_quote_code")
