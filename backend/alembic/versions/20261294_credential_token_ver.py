"""凭据绑定用户口令水位：改口令 = 该用户名下全部凭据轮换。

`apikey` / `pairing_code` 记录签发时 owner 的 `user_account.token_version`；
认证 / 兑换时与当前版本比对，落后的 apikey 返回 401 `auth.apikey_stale`、
配对码返回 403 `auth.pairing_code_stale`。

两列都 `NOT NULL DEFAULT 0`（PG11+ 加列不重写表），旧代码在新 schema 上照常跑：
先迁移后发代码。加列前签发的凭据默认 0，账号从未改过口令（版本 0）时继续有效。
"""
import sqlalchemy as sa

from alembic import op

revision = "20261294_credential_token_ver"
down_revision = "20261293_user_token_version"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("apikey", "pairing_code"):
        op.add_column(
            table,
            sa.Column(
                "user_token_version",
                sa.BigInteger(),
                nullable=False,
                server_default=sa.text("0"),
            ),
        )


def downgrade() -> None:
    for table in ("pairing_code", "apikey"):
        op.drop_column(table, "user_token_version")