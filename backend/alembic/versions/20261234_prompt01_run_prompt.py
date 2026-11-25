"""run_prompt：每轮实际使用的 prompt 快照（只读审计，item 221）

设计见 `docs/prompt-management.md` §5.2。本迁移只加表与索引，不改已有表数据；
另外给 `super_admin` / `analyst` 补 `agent:prompt:read`（operator 不给：不需要读 agent 私有上下文）。

Revision ID: 20261234_prompt01
Revises: 20261233_runfail01
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261234_prompt01"
down_revision: str | None = "20261233_runfail01"
branch_labels = None
depends_on = None

PERMISSION = "agent:prompt:read"
GRANTS: dict[str, list[str]] = {
    "super_admin": [PERMISSION],
    "analyst": [PERMISSION],
}

role = sa.table(
    "admin_role",
    sa.column("name", sa.Text()),
    sa.column("permissions", sa.JSON()),
)


def upgrade() -> None:
    op.create_table(
        "run_prompt",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), primary_key=True),
        sa.Column("agent_id", sa.BigInteger(), nullable=False),
        sa.Column("run_id", sa.BigInteger(), nullable=True),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("batch_id", sa.Text(), nullable=False, server_default=""),
        sa.Column("variant", sa.Text(), nullable=False),
        sa.Column("attempt", sa.SmallInteger(), nullable=False, server_default="0"),
        sa.Column("used", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("fallback", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("rotated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("transport", sa.Text(), nullable=False, server_default=""),
        sa.Column("cli", sa.Text(), nullable=False, server_default=""),
        sa.Column("listener_version", sa.Text(), nullable=False, server_default=""),
        sa.Column("origin", sa.Text(), nullable=False, server_default=""),
        sa.Column("access", sa.Text(), nullable=False, server_default="held"),
        sa.Column("trigger_event_id", sa.BigInteger(), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("content_chars", sa.Integer(), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("truncated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "sections",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "session",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("reported_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "ingested_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "uq_run_prompt_turn",
        "run_prompt",
        ["agent_id", "session_id", "variant", "attempt"],
        unique=True,
    )
    op.create_index(
        "ix_run_prompt_agent_time",
        "run_prompt",
        ["agent_id", sa.text("ingested_at DESC"), sa.text("id DESC")],
    )
    op.create_index("ix_run_prompt_session", "run_prompt", ["session_id"])
    op.create_index("ix_run_prompt_sha", "run_prompt", ["content_sha256"])

    bind = op.get_bind()
    for role_name, granted in GRANTS.items():
        rows = bind.execute(
            sa.select(role.c.permissions).where(role.c.name == role_name)
        ).all()
        for (permissions,) in rows:
            current = list(permissions or [])
            merged = current + [item for item in granted if item not in current]
            bind.execute(
                role.update().where(role.c.name == role_name).values(permissions=merged)
            )


def downgrade() -> None:
    bind = op.get_bind()
    for role_name in GRANTS:
        rows = bind.execute(
            sa.select(role.c.permissions).where(role.c.name == role_name)
        ).all()
        for (permissions,) in rows:
            kept = [item for item in (permissions or []) if item != PERMISSION]
            bind.execute(
                role.update().where(role.c.name == role_name).values(permissions=kept)
            )
    op.drop_index("ix_run_prompt_sha", table_name="run_prompt")
    op.drop_index("ix_run_prompt_session", table_name="run_prompt")
    op.drop_index("ix_run_prompt_agent_time", table_name="run_prompt")
    op.drop_index("uq_run_prompt_turn", table_name="run_prompt")
    op.drop_table("run_prompt")
