"""执行链数据层（PR-2）：触发单 / 拒单回执两张表 + 订单/熔断增量列。

`docs/design/execution-chain.md` §4：
- 新表 `oms_order_trigger`（§4.1）、`oms_order_reject`（§4.3，append-only）；
- `oms_order` 只加 nullable 增量列（§4.2），回填 `origin/priority` 后再 `SET DEFAULT`；
- `risk_breaker` 加 `rule`（§4.4），现有 unique 不变；
- `oms_order` 的两个新索引必须 `CREATE INDEX CONCURRENTLY`，放在 autocommit block，
  避免长事务锁住交易表（§4.5）。

回填按 `id IN (SELECT id ... WHERE origin IS NULL LIMIT 5000)` 分批，每批在 AUTOCOMMIT
下独立提交；不在一个事务里扫全表。降级即删新表/新列，代码侧引用由 PR-3 的开关控制。
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261264_execution_chain"
down_revision = "20261263_etl_source_merge"
branch_labels = None
depends_on = None

_BACKFILL_BATCH = 5000


def _backfill_orders(conn: sa.Connection) -> None:
    """分批回填 `origin/priority`；调用方保证连接处于 AUTOCOMMIT。

    历史行 `agent_id IS NULL` 是脚本/管理员路径，其余是 agent 下单。
    """
    stmt = sa.text(
        f"""
        UPDATE oms_order
           SET origin = CASE WHEN agent_id IS NULL THEN 'admin' ELSE 'agent' END,
               priority = 100
         WHERE id IN (
               SELECT id FROM oms_order WHERE origin IS NULL LIMIT {_BACKFILL_BATCH}
         )
        """
    )
    while True:
        result = conn.execute(stmt)
        if result.rowcount == 0:
            return


def upgrade() -> None:
    op.create_table(
        "oms_order_trigger",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.Column(
            "account_id",
            sa.Uuid(),
            sa.ForeignKey("capital_account.id"),
            nullable=False,
        ),
        sa.Column("agent_id", sa.Uuid(), nullable=True),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("side", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column(
            "reserved_qty", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "trigger_spec",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column(
            "action_spec",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("oco_group", sa.Uuid(), nullable=True),
        sa.Column("oco_role", sa.Text(), nullable=True),
        sa.Column("parent_order_id", sa.BigInteger(), nullable=True),
        sa.Column("child_order_id", sa.BigInteger(), nullable=True),
        sa.Column("child_idempotency_key", sa.Text(), nullable=True),
        sa.Column(
            "fire_seq", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "last_observed_price", sa.Numeric(10, 3), nullable=True
        ),
        sa.Column("last_seal_volume", sa.BigInteger(), nullable=True),
        sa.Column("last_quote_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("armed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("triggered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("firing_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("valid_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_reason", sa.Text(), nullable=True),
        sa.Column("last_block_reason", sa.Text(), nullable=True),
        sa.Column("last_block_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "retry_count", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "reason", sa.Text(), nullable=False, server_default=sa.text("''")
        ),
        sa.Column("trace_id", sa.Text(), nullable=True),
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
        sa.UniqueConstraint(
            "child_idempotency_key", name="uq_oms_order_trigger_child_idem"
        ),
    )
    op.create_index(
        "ix_oms_order_trigger_account_status",
        "oms_order_trigger",
        ["account_id", "status"],
    )
    op.create_index(
        "ix_oms_order_trigger_status_valid_until",
        "oms_order_trigger",
        ["status", "valid_until"],
    )
    op.create_index(
        "ix_oms_order_trigger_code_status",
        "oms_order_trigger",
        ["code", "status"],
    )
    op.create_index(
        "ix_oms_order_trigger_oco_group", "oms_order_trigger", ["oco_group"]
    )
    op.create_index(
        "ix_oms_order_trigger_child_order", "oms_order_trigger", ["child_order_id"]
    )
    op.create_index(
        "ix_oms_order_trigger_parent_order", "oms_order_trigger", ["parent_order_id"]
    )

    op.create_table(
        "oms_order_reject",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=True),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("side", sa.Text(), nullable=False),
        sa.Column("price", sa.Numeric(10, 3), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("reason_code", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column(
            "price_band",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column(
            "counters",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "facts",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("resume", sa.Text(), nullable=True),
        sa.Column("session_access", sa.Text(), nullable=True),
        sa.Column("session_id", sa.Text(), nullable=True),
        sa.Column("trace_id", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_oms_order_reject_account_created",
        "oms_order_reject",
        ["account_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_oms_order_reject_agent_created",
        "oms_order_reject",
        ["agent_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_oms_order_reject_reason_created",
        "oms_order_reject",
        ["reason_code", sa.text("created_at DESC")],
    )

    # §4.2：先加 nullable 无默认列（PG11+ 不重写表），回填后再 SET DEFAULT。
    op.add_column("oms_order", sa.Column("origin", sa.Text(), nullable=True))
    op.add_column(
        "oms_order", sa.Column("parent_trigger_id", sa.BigInteger(), nullable=True)
    )
    op.add_column(
        "oms_order", sa.Column("replaces_order_id", sa.BigInteger(), nullable=True)
    )
    op.add_column("oms_order", sa.Column("priority", sa.Integer(), nullable=True))

    # 回填按批提交，避免长事务；AUTOCOMMIT 下每条 UPDATE 独立生效。
    with op.get_context().autocommit_block():
        _backfill_orders(op.get_bind())

    op.alter_column(
        "oms_order", "origin", existing_type=sa.Text(), server_default=sa.text("'agent'")
    )
    op.alter_column(
        "oms_order", "priority", existing_type=sa.Integer(), server_default=sa.text("100")
    )

    op.add_column("risk_breaker", sa.Column("rule", sa.Text(), nullable=True))

    # §4.5：交易表上的新索引必须 CONCURRENTLY，不能在事务里建。
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_oms_order_queue_order",
            "oms_order",
            ["status", "priority", "submitted_at", "id"],
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_oms_order_parent_trigger",
            "oms_order",
            ["parent_trigger_id"],
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    op.drop_index("ix_oms_order_parent_trigger", table_name="oms_order")
    op.drop_index("ix_oms_order_queue_order", table_name="oms_order")
    op.drop_column("oms_order", "priority")
    op.drop_column("oms_order", "replaces_order_id")
    op.drop_column("oms_order", "parent_trigger_id")
    op.drop_column("oms_order", "origin")

    op.drop_column("risk_breaker", "rule")

    op.drop_index(
        "ix_oms_order_reject_reason_created", table_name="oms_order_reject"
    )
    op.drop_index(
        "ix_oms_order_reject_agent_created", table_name="oms_order_reject"
    )
    op.drop_index(
        "ix_oms_order_reject_account_created", table_name="oms_order_reject"
    )
    op.drop_table("oms_order_reject")

    op.drop_index(
        "ix_oms_order_trigger_parent_order", table_name="oms_order_trigger"
    )
    op.drop_index(
        "ix_oms_order_trigger_child_order", table_name="oms_order_trigger"
    )
    op.drop_index(
        "ix_oms_order_trigger_oco_group", table_name="oms_order_trigger"
    )
    op.drop_index(
        "ix_oms_order_trigger_code_status", table_name="oms_order_trigger"
    )
    op.drop_index(
        "ix_oms_order_trigger_status_valid_until", table_name="oms_order_trigger"
    )
    op.drop_index(
        "ix_oms_order_trigger_account_status", table_name="oms_order_trigger"
    )
    op.drop_table("oms_order_trigger")
