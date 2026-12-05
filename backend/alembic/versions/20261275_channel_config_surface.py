"""渠道配置面 S2：`channel_app` / `channel_link_code` + 绑定/身份来源列。

B 口径（`docs/design/channel-config-surface.md` §3、§4.1）：

- `channel_app`：平台级凭据的**主存储**，一行一个 provider；密钥列存 Fernet 密文
  （`v1:` 前缀），主密钥 `CHANNEL_SECRET_KEY` 只进 env。admin `/admin/channels`
  写入，`resolve()` 先读这里、没有该 provider 的行才回落到 `.env`。
- `channel_link_code`：owner 自助配对码（S4 用），10 分钟过期、一次性消费。
- `channel_binding.created_by/source` 与 `channel_identity.source`：记录绑定从哪来
  （页面 / 配对码 / 入站），历史行由 server_default 回填（`''` / `manual`）。
- `ux_channel_binding_active_inbound`：同一外部会话同方向至多一条启用中的入站绑定，
  与已有的 `ux_channel_binding_active_outbound` 对称，靠库挡住并发切换。

Revision ID: 20261275_channel_config_surface
Revises: 20261274_trade_rule
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261275_channel_config_surface"
down_revision = "20261274_trade_rule"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "channel_app",
        sa.Column("provider", sa.Text(), primary_key=True),
        sa.Column(
            "app_id", sa.Text(), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "agent_id", sa.Text(), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "secret_enc", sa.Text(), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "verification_token_enc",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "encrypt_key_enc", sa.Text(), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "encoding_aes_key_enc",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "token_enc", sa.Text(), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column(
            "callback_override",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "metadata",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "updated_by", sa.Text(), nullable=False, server_default=sa.text("''")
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
    )

    op.create_table(
        "channel_link_code",
        sa.Column("code", sa.Text(), primary_key=True),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("target_kind", sa.Text(), nullable=False),
        sa.Column("target_id", sa.Text(), nullable=False),
        sa.Column("external_type", sa.Text(), nullable=False),
        sa.Column("binding_id", sa.BigInteger(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_channel_link_code_provider_expires",
        "channel_link_code",
        ["provider", "expires_at"],
    )
    op.create_index(
        "ix_channel_link_code_user_created",
        "channel_link_code",
        ["user_id", "created_at"],
    )

    op.add_column(
        "channel_binding",
        sa.Column(
            "created_by", sa.Text(), nullable=False, server_default=sa.text("''")
        ),
    )
    op.add_column(
        "channel_binding",
        sa.Column(
            "source", sa.Text(), nullable=False, server_default=sa.text("'manual'")
        ),
    )
    op.create_index(
        "ix_channel_binding_channel_target",
        "channel_binding",
        ["channel", "target_kind", "target_id"],
    )
    op.create_index(
        "ux_channel_binding_active_inbound",
        "channel_binding",
        ["channel", "external_type", "external_id"],
        unique=True,
        postgresql_where=sa.text("enabled AND direction IN ('inbound', 'both')"),
    )

    op.add_column(
        "channel_identity",
        sa.Column(
            "source", sa.Text(), nullable=False, server_default=sa.text("'manual'")
        ),
    )


def downgrade() -> None:
    op.drop_column("channel_identity", "source")
    op.drop_index("ux_channel_binding_active_inbound", table_name="channel_binding")
    op.drop_index(
        "ix_channel_binding_channel_target", table_name="channel_binding"
    )
    op.drop_column("channel_binding", "source")
    op.drop_column("channel_binding", "created_by")
    op.drop_index(
        "ix_channel_link_code_user_created", table_name="channel_link_code"
    )
    op.drop_index(
        "ix_channel_link_code_provider_expires", table_name="channel_link_code"
    )
    op.drop_table("channel_link_code")
    op.drop_table("channel_app")
