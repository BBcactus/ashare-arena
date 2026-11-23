"""account_equity_daily: 日终权益快照（让日历的盈亏不再恒 null）

`/calendar` 的 `pnl` 之前恒为 `null` + `pnl.history_unavailable`：`capital_account`
只存 `day_start_equity`（当天基准，每天 09:20 被 `record_day_start_equity` 覆盖），
日与日之间的权益无从回溯，文档里承诺的 `leaderboard_snapshot` 代码里根本不存在。

这里落一张每日快照表，日历按 `(account_id, trade_date)` 区间读，算两种口径：
- 含出入金：`equity_close - 上一交易日 equity_close`
- 剔除出入金：再减 `net_flow`

`net_flow` 是快照生成时算好写进来的（当日至上一交易日之间的净出入金），读路径不再
反查流水。幂等靠 `uq_account_equity_daily_account_date`：同一天重跑只更新不新增，这条
唯一索引同时承担日历的区间查询，不再重复建同列索引。

`account_id` 用 `ON DELETE CASCADE`：快照是派生数据，不该像成交/流水那样挡住账户物理
删除（`DeleteAccount` 只拦有业务记录的账户）。

Revision ID: 20261212_account_equity_daily
Revises: 20261124_playbook_owner
Create Date: 2026-11-23 23:20:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261212_account_equity_daily"
down_revision: str | None = "20261124_playbook_owner"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "account_equity_daily",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("account_id", sa.BigInteger(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("equity_close", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column("cash_close", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column(
            "net_flow",
            sa.Numeric(precision=18, scale=2),
            server_default=sa.text("0.00"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["capital_account.id"],
            name="fk_account_equity_daily_account",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "account_id", "trade_date", name="uq_account_equity_daily_account_date"
        ),
    )


def downgrade() -> None:
    op.drop_table("account_equity_daily")
