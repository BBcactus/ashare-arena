"""Agent config change requests: request-approval ledger (D4).

`agent.role` 是 TEXT 名字、没有 FK，agent 自己也不能改角色（角色是 owner 的授权边界）。
本表是「申请-批准」的台账：agent 提一条 pending，owner 批准时改 `agent.role` 并把同一行
标成 approved；拒绝保留理由。

三处刻意设计：

- **不建 FK 到 `agent`**：agent 被硬删后申请要留档（谁申请过什么），外键会连带删掉历史；
- **`owner_user_id` 是快照**：审批只由申请当时的 owner 做，agent 过户后旧申请不给新 owner 批；
- **部分唯一索引 `(agent_id, kind) WHERE status='pending'`**：同一 agent 同一个 kind 只允许
  一条待批，用例层把重复申请拦成幂等返回，库里这层兜并发。

`event_id` 指向 `event.id`，同样不建 FK（事件表属共享内核，跨域只存 id）。
"""
import sqlalchemy as sa

from alembic import op

revision = "20261256_agent_config_request"
down_revision = "20261255_account_playbook"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_config_request",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("current", sa.Text(), nullable=False),
        sa.Column("requested", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("requested_by", sa.Text(), nullable=False),
        sa.Column(
            "requested_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_by", sa.Text(), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("event_id", sa.BigInteger(), nullable=True),
    )
    op.create_index(
        "ix_agent_config_request_owner",
        "agent_config_request",
        ["owner_user_id", "status", "id"],
    )
    op.create_index(
        "ix_agent_config_request_agent",
        "agent_config_request",
        ["agent_id", "id"],
    )
    op.create_index(
        "uq_agent_config_request_pending",
        "agent_config_request",
        ["agent_id", "kind"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("uq_agent_config_request_pending", table_name="agent_config_request")
    op.drop_index("ix_agent_config_request_agent", table_name="agent_config_request")
    op.drop_index("ix_agent_config_request_owner", table_name="agent_config_request")
    op.drop_table("agent_config_request")
