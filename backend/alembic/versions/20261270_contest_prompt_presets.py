"""Add managed contest prompt presets.

Revision ID: 20261270_contest_prompt_presets
Revises: 20261269_channel_binding
"""
import sqlalchemy as sa

from alembic import op

revision = "20261270_contest_prompt_presets"
down_revision = "20261269_channel_binding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "contest_prompt_preset",
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("contest_prompt_preset")
