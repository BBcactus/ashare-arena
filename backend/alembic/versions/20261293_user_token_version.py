"""user_account.token_version：改口令 / 管理员重置后让旧 JWT 立即失效。

签发 JWT 时把账号当前 `token_version` 写进 `ver`；请求回库比对不等即 401。
新增列默认 0（PG11+ 加 `NOT NULL DEFAULT 0` 是元数据操作，不重写表），
加列前签发的 token 没有 `ver`，按 0 兼容。
"""
import sqlalchemy as sa

from alembic import op

revision = "20261293_user_token_version"
# 接在 #343 的 `20261293_identity_purge_indexes` 之后（两者原本都从
# `20261292_order_replaced_by` 分出，会形成双头）；本迁移未发布，直接改链保持单头。
down_revision = "20261293_identity_purge_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user_account",
        sa.Column(
            "token_version",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )


def downgrade() -> None:
    op.drop_column("user_account", "token_version")