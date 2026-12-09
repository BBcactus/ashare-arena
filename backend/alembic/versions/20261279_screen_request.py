"""S4：`screen_request` 选股请求状态机。

设计：`docs/design/stock-screener-design.md` §6.4。为什么不复用 `chat_message`：
一次「一句话 → 结构化条件」的往返需要 pending 状态、10 分钟 TTL 与
`client_request_id` 幂等键；聊天表是 append-only 消息，混入会污染未读/撤回/群聊
语义，也无法按状态做过期扫描。

本迁移同时给存量 agent 的 `wake_policy."on"` 补 `human.screen_request`：
只补**仍在收 `human.directive` 的 active agent**，避免给已静默的 agent 加噪。

Revision ID: 20261279_screen_request
Revises: 20261278_fact_valuation
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261279_screen_request"
down_revision = "20261278_fact_valuation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "screen_request",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("request_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("agent_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("client_request_id", sa.Text(), nullable=True),
        sa.Column(
            "status",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
        sa.Column("parsed", postgresql.JSONB(), nullable=True),
        sa.Column("parse_error", postgresql.JSONB(), nullable=True),
        sa.Column("wake_id", sa.BigInteger(), nullable=True),
        sa.Column("event_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("request_id", name="uq_screen_request_request_id"),
        sa.CheckConstraint(
            "status in ('pending','parsed','rejected','expired','failed')",
            name="ck_screen_request_status",
        ),
    )
    op.create_index(
        "ux_screen_request_client",
        "screen_request",
        ["user_id", "client_request_id"],
        unique=True,
        postgresql_where=sa.text("client_request_id IS NOT NULL"),
    )
    op.create_index(
        "ix_screen_request_agent_created",
        "screen_request",
        ["agent_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_screen_request_pending",
        "screen_request",
        ["status", "expires_at"],
        postgresql_where=sa.text("status = 'pending'"),
    )

    # 存量回填：仍在收人工指令的 active agent 才补选股请求订阅。
    op.execute(
        """
        UPDATE wake_policy wp
           SET "on" = wp."on" || '["human.screen_request"]'::jsonb
         WHERE jsonb_typeof(wp."on") = 'array'
           AND wp."on" @> '["human.directive"]'::jsonb
           AND NOT (wp."on" @> '["human.screen_request"]'::jsonb)
           AND EXISTS (
                 SELECT 1 FROM agent a
                  WHERE a.id = wp.agent_id
                    AND a.status = 'active'
                    AND a.deleted_at IS NULL
               )
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE wake_policy
           SET "on" = "on" - 'human.screen_request'
         WHERE jsonb_typeof("on") = 'array'
           AND "on" @> '["human.screen_request"]'::jsonb
        """
    )
    op.drop_index("ix_screen_request_pending", table_name="screen_request")
    op.drop_index("ix_screen_request_agent_created", table_name="screen_request")
    op.drop_index("ux_screen_request_client", table_name="screen_request")
    op.drop_table("screen_request")
