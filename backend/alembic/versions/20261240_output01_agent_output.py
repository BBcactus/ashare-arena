"""agent_output：agent 产出的服务端索引与正文快照（item 243 S5）。

为什么加这张表：agent 的产出（日记 / 计划复盘 / 日复盘 / 深度研究 / 笔记）现在只是
workdir 里的散文件，没人索引，前端看不到、跨机器丢、也分享不出去。这张表做**索引 +
正文快照**：workdir 的 `outputs/<kind>/<date>-<slug>.md` 仍是草稿，服务端按
`(agent_id, slug)` 建索引；正文 ≤256KB 存 `content_md`，更大的落盘（`content_path`
存相对路径，不存 workdir——`_retire` 会删 workdir）。

`visibility` 默认 `private`（agent + owner 可见），`room` 只能 owner 显式设；`version`
只在正文变化时 +1（改可见性不动它）。`deleted_at` 软删除，盘上正文留档。

Revision ID: 20261240_output01
Revises: 20261239_memfile01
Create Date: 2026-11-27
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261240_output01"
down_revision: str | None = "20261239_memfile01"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "agent_output",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("agent_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column(
            "content_md", sa.Text(), server_default=sa.text("''"), nullable=False
        ),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("content_path", sa.Text(), nullable=True),
        sa.Column("source_path", sa.Text(), nullable=True),
        sa.Column(
            "visibility", sa.Text(), server_default=sa.text("'private'"), nullable=False
        ),
        sa.Column("room_id", sa.BigInteger(), nullable=True),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trace_id", sa.Text(), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "size_bytes", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("version >= 1", name="version_positive"),
        sa.CheckConstraint("size_bytes >= 0", name="size_bytes_non_negative"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("agent_id", "slug", name="uq_agent_output_agent_slug"),
    )
    op.create_index(
        "ix_agent_output_agent_created",
        "agent_output",
        ["agent_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_agent_output_agent_created", table_name="agent_output")
    op.drop_table("agent_output")
