"""Account-level playbook: each account may pin its own main playbook.

账户级主打法（design `strategy-role-account-alignment.md` §C/D2）：此前决定 prompt 与
下单校验的只有 agent 级单值 `agent.playbook_id`，一个 agent 绑多个账户时全共用一套打法。
新增 `capital_account.playbook_id` 可空：非空 = 该账户自己的主打法；NULL = 回退 agent
主打法（存量账户零变更）。

刻意**不建 FK**（与 `agent.playbook_id` 同一口径）：打法删除不级联清账户设置，
悬空的 id 由下单闸门按「白名单非空且取不到 key」失败关闭。列类型与 `ID`（BigInteger）
一致，便于与 `agent.playbook_id` 对读。
"""
import sqlalchemy as sa

from alembic import op

revision = "20261255_account_playbook"
down_revision = "20261254_quiet_news_digest"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "capital_account",
        sa.Column("playbook_id", sa.BigInteger(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("capital_account", "playbook_id")
