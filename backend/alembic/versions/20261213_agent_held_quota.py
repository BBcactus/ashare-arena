"""agent.max_held_orders_per_day: 平台唤醒会话的每日自主下单上限

item 129（owner 2026-11-24）：「交易时段内限量自主：受 mandate + 每日 N 单约束」。
held 会话从此可以在连续竞价下单，所以多出一道闸——每个交易日「平台唤醒后自己下的」
委托笔数上限 N。N 挂在 agent 上（它是「这个 agent 有多自主」的属性，不是账户授权，
所以不进 mandate），默认 10。

存量 agent 靠 `server_default=text('10')` 直接拿到默认值：`ADD COLUMN ... NOT NULL
DEFAULT 10` 在 PostgreSQL 11+ 是元数据级操作，不需要回填脚本，也不需要读时兜底
（读时兜底会让「DB 里是 NULL」和「限 10 笔」两套语义并存，反而多一种状态）。

`0` 是合法值，语义是「该 agent 完全不许自主下单」（只许 owner 指令），不是「没配置」。

Revision ID: 20261213_agent_held_quota
Revises: 20261213_chat_recall_actor
Create Date: 2026-11-24 00:52:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261213_agent_held_quota"
down_revision: str | None = "20261213_chat_recall_actor"
branch_labels = None
depends_on = None


def _columns() -> set[str]:
    return {col["name"] for col in sa.inspect(op.get_bind()).get_columns("agent")}


def upgrade() -> None:
    # 幂等：这一列在落地过程中曾被手工 apply 到共享 dev 库一次（该库的 alembic_version
    # 停在另一条分支的 `20261213_chat_recall_actor`，本分支跑不了 `alembic upgrade`）。
    # 合并后真跑迁移时，`ADD COLUMN` 撞上已存在的列会直接失败，所以按存在与否判断。
    if "max_held_orders_per_day" in _columns():
        return
    op.add_column(
        "agent",
        sa.Column(
            "max_held_orders_per_day",
            sa.BigInteger(),
            server_default=sa.text("10"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    if "max_held_orders_per_day" not in _columns():
        return
    op.drop_column("agent", "max_held_orders_per_day")