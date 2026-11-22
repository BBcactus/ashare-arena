"""砍掉 agent 授权额度（`agent.capital` / `role.mandate.capital`）

owner 口径（2026-11-22）：真钱只有 `user_capital`（用户本金池，item 45）。
`agent.capital` 是历史遗留的「授权额度」——只是展示用的假基数，风控按账户权益
（`cash + Σ(持仓市值)`）算比例，从不读它，界面上却写「本金 10 万」，与账户实际
资金无关，属于误导性展示。故整列删除，角色只留打法 + 风控比例。

- `agent.capital`：`drop_column`。
- `role.mandate`（jsonb）：`mandate - 'capital'` 逐行删键，避免旧数据继续被读出。

Revision ID: 20261202_drop_capital
Revises: 20261201_capital_pool
Create Date: 2026-11-22 20:10:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261202_drop_capital"
down_revision: str | None = "20261201_capital_pool"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute('UPDATE "role" SET mandate = mandate - \'capital\' WHERE mandate ? \'capital\'')
    op.drop_column("agent", "capital")


def downgrade() -> None:
    """恢复列与键，但**不还原历史金额**——原值已随升级丢失，统一写 0。

    降级后若要继续用授权额度，需要人工按账户本金回填。
    """
    op.add_column(
        "agent",
        sa.Column("capital", sa.Numeric(20, 2), nullable=False, server_default="0"),
    )
    op.execute(
        'UPDATE "role" SET mandate = '
        'jsonb_set(mandate, \'{capital}\', to_jsonb(0), true) '
        "WHERE NOT (mandate ? 'capital')"
    )
