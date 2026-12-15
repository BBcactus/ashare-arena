"""会话版本与凭据版本拆开：改口令默认全量轮换，也可保留 agent 凭据。

- `user_account.token_version` 继续管用户 JWT / SSE（改口令总是 +1）。
- 新增 `user_account.credential_version` 管该用户名下 apikey 与未兑换配对码；
  口令重置默认两个都 +1（全量轮换），显式 `revoke_agent_credentials=false` 时只 +1
  `token_version`，agent 凭据继续可用。
- `apikey` / `pairing_code` 的 20261294 列改名为 `user_credential_version`，语义对齐。

所有变更都向后兼容：新列带 server default，改名只影响尚未发布的 20261294 列。
"""
import sqlalchemy as sa

from alembic import op

revision = "20261295_cred_version_split"
down_revision = "20261294_credential_token_ver"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user_account",
        sa.Column(
            "credential_version",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    # 20261294 的 apikey / 配对码记的是 owner 当时的 `token_version`；拆列时把凭据水位
    # 对齐到当前会话水位，否则已因重置被拒的旧凭据（记 0、账号已到 1）会在改列后
    # 「落后数对齐」而复活，同时重置后新签的凭据会被误判失效。
    op.execute(
        "UPDATE user_account SET credential_version = token_version "
        "WHERE credential_version <> token_version"
    )
    op.alter_column(
        "apikey", "user_token_version", new_column_name="user_credential_version"
    )
    op.alter_column(
        "pairing_code", "user_token_version", new_column_name="user_credential_version"
    )


def downgrade() -> None:
    op.alter_column(
        "pairing_code", "user_credential_version", new_column_name="user_token_version"
    )
    op.alter_column(
        "apikey", "user_credential_version", new_column_name="user_token_version"
    )
    op.drop_column("user_account", "credential_version")