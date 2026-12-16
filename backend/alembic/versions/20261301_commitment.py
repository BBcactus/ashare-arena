"""承诺履约：父记录、每次议程实例、可信运行/产物连接。

`docs/design/agent-proactive-memory.md` 第二片（承诺履约）。最小持久化：

- `agent_commitment`：一条明确承诺（一次 / 每交易日），只存结构化事实；
- `agenda_item.commitment_id / trigger_event_id / dispatched_at`：每次实际排程与派发证据；
- `(commitment_id, due_at)` 部分唯一索引：并发派发 / 重启 / 重投不重复落行；
- `run_record.trigger_event_id` / `agent_output.run_id`：把一次执行与产物钉到具体触发。

所有新列可空、新表无存量回填；升降级只动本片对象。

Revision ID: 20261301_commitment
Revises: 20261300_session_digest
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261301_commitment"
down_revision = "20261300_session_digest"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_commitment",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=True),
        sa.Column("room_id", sa.Integer(), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("cadence", sa.Text(), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "execution_window_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("3600"),
        ),
        sa.Column(
            "required_tools",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "required_artifacts",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("data_window_start", sa.DateTime(timezone=True), nullable=True),
        sa.Column("data_window_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("source_message_id", sa.BigInteger(), nullable=True),
        sa.Column("reply_message_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_by", sa.Text(), nullable=False, server_default=sa.text("'agent'")
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("canceled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("superseded_by", sa.Text(), nullable=True),
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_agent_commitment_agent_due",
        "agent_commitment",
        ["agent_id", "due_at"],
    )
    op.create_index(
        "ix_agent_commitment_agent_owner",
        "agent_commitment",
        ["agent_id", "owner_user_id"],
    )

    # 自建只读工具的**授权引用**：只存名字，不存命令 / 脚本 / URL。
    op.create_table(
        "agent_readonly_tool",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("label", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "agent_id", "name", name="uq_agent_readonly_tool_agent_name"
        ),
    )
    op.create_index(
        "ix_agent_readonly_tool_agent", "agent_readonly_tool", ["agent_id"]
    )

    op.add_column("agenda_item", sa.Column("commitment_id", sa.Text(), nullable=True))
    op.add_column(
        "agenda_item", sa.Column("trigger_event_id", sa.BigInteger(), nullable=True)
    )
    op.add_column(
        "agenda_item",
        sa.Column("dispatched_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_agenda_item_commitment", "agenda_item", ["commitment_id"])
    op.create_index(
        "uq_agenda_item_commitment_due",
        "agenda_item",
        ["commitment_id", "due_at"],
        unique=True,
        postgresql_where=sa.text("commitment_id IS NOT NULL"),
    )

    op.add_column("run_record", sa.Column("trigger_event_id", sa.BigInteger(), nullable=True))
    op.create_index(
        "ix_run_record_trigger_event", "run_record", ["trigger_event_id"]
    )

    op.add_column("agent_output", sa.Column("run_id", sa.BigInteger(), nullable=True))
    op.create_index("ix_agent_output_run", "agent_output", ["run_id"])


def downgrade() -> None:
    op.drop_index("ix_agent_output_run", table_name="agent_output")
    op.drop_column("agent_output", "run_id")

    op.drop_index("ix_run_record_trigger_event", table_name="run_record")
    op.drop_column("run_record", "trigger_event_id")

    op.drop_index("uq_agenda_item_commitment_due", table_name="agenda_item")
    op.drop_index("ix_agenda_item_commitment", table_name="agenda_item")
    op.drop_column("agenda_item", "dispatched_at")
    op.drop_column("agenda_item", "trigger_event_id")
    op.drop_column("agenda_item", "commitment_id")

    op.drop_index("ix_agent_readonly_tool_agent", table_name="agent_readonly_tool")
    op.drop_table("agent_readonly_tool")

    op.drop_index("ix_agent_commitment_agent_owner", table_name="agent_commitment")
    op.drop_index("ix_agent_commitment_agent_due", table_name="agent_commitment")
    op.drop_table("agent_commitment")
