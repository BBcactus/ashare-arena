"""外部 IM 绑定与身份映射（事件驱动通道 S2：飞书入站）。

`channel_binding`：飞书会话（chat_id）/ 用户（open_id）↔ 平台目标（agent / room / user）。
`channel_identity`：飞书用户 → 平台 `user_account`，`trusted` 决定能不能以 FULL 权限发指令。
字段与绑定模型见 `docs/design/event-driven-channels-feishu.md` §4.6。

`ux_channel_binding_active_outbound` 是「单选激活」的库级兜底：同一 target
（agent / room）同一时刻至多一条 `enabled` 的出站绑定；并发切换时应用层的
「先关旧再开新」会漏，靠这条部分唯一索引挡住。

Revision ID: 20261269_channel_binding
Revises: 20261268_event_delivery
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261269_channel_binding"
down_revision = "20261268_event_delivery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "channel_binding",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("owner_user_id", sa.Uuid(), nullable=False),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("external_type", sa.Text(), nullable=False),
        sa.Column("external_id", sa.Text(), nullable=False),
        sa.Column("external_name", sa.Text()),
        sa.Column("target_kind", sa.Text(), nullable=False),
        sa.Column("target_id", sa.Text(), nullable=False),
        sa.Column("direction", sa.Text(), nullable=False, server_default=sa.text("'both'")),
        sa.Column("reply_mode", sa.Text(), nullable=False, server_default=sa.text("'mirror'")),
        sa.Column("notify", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("metadata", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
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
        sa.UniqueConstraint(
            "channel",
            "external_type",
            "external_id",
            "target_kind",
            "target_id",
            name="uq_channel_binding_target",
        ),
    )
    op.create_index("ix_channel_binding_owner", "channel_binding", ["owner_user_id"])
    op.create_index(
        "ix_channel_binding_external",
        "channel_binding",
        ["channel", "external_type", "external_id"],
    )
    op.create_index(
        "ux_channel_binding_active_outbound",
        "channel_binding",
        ["target_kind", "target_id"],
        unique=True,
        postgresql_where=sa.text("enabled AND direction IN ('outbound', 'both')"),
    )

    op.create_table(
        "channel_identity",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("external_user_id", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("display_name", sa.Text()),
        sa.Column("trusted", sa.Boolean(), nullable=False, server_default=sa.text("false")),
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
        sa.UniqueConstraint(
            "channel", "external_user_id", name="uq_channel_identity_external"
        ),
    )
    op.create_index("ix_channel_identity_user", "channel_identity", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_channel_identity_user", table_name="channel_identity")
    op.drop_table("channel_identity")
    op.drop_index("ux_channel_binding_active_outbound", table_name="channel_binding")
    op.drop_index("ix_channel_binding_external", table_name="channel_binding")
    op.drop_index("ix_channel_binding_owner", table_name="channel_binding")
    op.drop_table("channel_binding")
