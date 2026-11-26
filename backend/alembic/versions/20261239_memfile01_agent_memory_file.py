"""agent_memory_file：记忆文件的服务端快照（item 243 S4）。

为什么加这张表：owner 2026-11-26 定了「记忆文件为准 + 服务端快照、冲突保留两份」。
agent 在 workdir 里直接读写 `MEMORY.md` / `memory/**/*.md`，服务端只存快照供跨机器、
跨 workdir 下发；`(agent_id, path)` 唯一，`version` 是乐观锁（listener 上传带
`base_version`，对不上 409）。desk / note / plan / agenda 四张结构化记忆表不动。

Revision ID: 20261239_memfile01
Revises: 20261238_ctxsession01
Create Date: 2026-11-26
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261239_memfile01"
down_revision: str | None = "20261238_ctxsession01"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "agent_memory_file",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("agent_id", sa.BigInteger(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("size", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("version >= 1", name="version_positive"),
        sa.CheckConstraint("size >= 0", name="size_non_negative"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "agent_id", "path", name="uq_agent_memory_file_agent_path"
        ),
    )


def downgrade() -> None:
    op.drop_table("agent_memory_file")
