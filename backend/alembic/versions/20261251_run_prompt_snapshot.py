"""Freeze wake inputs and issued prompt per run."""

from sqlalchemy import Column, text
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261251_run_prompt_snapshot"
down_revision = "20261250_identity_uuid"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("uq_run_prompt_turn", table_name="run_prompt")
    op.create_index(
        "uq_run_prompt_turn",
        "run_prompt",
        ["agent_id", "session_id", "variant", "attempt"],
        unique=True,
        postgresql_where=text("run_id IS NULL"),
    )
    op.create_index(
        "uq_run_prompt_attempt",
        "run_prompt",
        ["agent_id", "run_id", "session_id", "variant", "attempt"],
        unique=True,
        postgresql_where=text("run_id IS NOT NULL"),
    )
    for name in ("prompt_claim", "prompt_snapshot"):
        op.add_column("run_record", Column(name, JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_index("uq_run_prompt_attempt", table_name="run_prompt")
    op.drop_index("uq_run_prompt_turn", table_name="run_prompt")
    op.create_index(
        "uq_run_prompt_turn",
        "run_prompt",
        ["agent_id", "session_id", "variant", "attempt"],
        unique=True,
    )
    op.drop_column("run_record", "prompt_snapshot")
    op.drop_column("run_record", "prompt_claim")
