"""删 agent / 删号清库按 `agent_id` 扫 `oms_order` / `risk_breaker` 的索引。

`DeleteAgent` 在持有 agent 行锁的事务里调 `open_exposure` / `inspect`（按 `agent_id`
统计在途与历史）和 `purge_runtime`（按 `agent_id` 删熔断行）；这两列此前没有索引，
1M 行量级下单次扫描 ~580ms，锁持有时间随历史线性增长，并会放大与签发/解绑的排队。
补普通 btree 索引后锁内查找从全表扫降为索引查找，锁持有上界与 `oms_order` / `risk_breaker`
的总行数脱钩（仍与「这个 agent 自己的行数」相关，那是业务实际要处理的量）。

只加索引、不改表结构；downgrade 逆序删除。模型侧声明在
`app/trading/infrastructure/models.py`（`alembic check` 靠它保持无漂移）。
"""
from alembic import op

revision = "20261293_identity_purge_indexes"
down_revision = "20261292_order_replaced_by"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_oms_order_agent_id", "oms_order", ["agent_id"])
    op.create_index("ix_risk_breaker_agent_id", "risk_breaker", ["agent_id"])


def downgrade() -> None:
    op.drop_index("ix_risk_breaker_agent_id", table_name="risk_breaker")
    op.drop_index("ix_oms_order_agent_id", table_name="oms_order")