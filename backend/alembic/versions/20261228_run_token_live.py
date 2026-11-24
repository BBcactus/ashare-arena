"""run_token_live: 运行账上的「进行中累计 token」（item 111 / S3）

为什么加：深度研究一轮可能跑 20–60 分钟，owner 在此期间看不到任何进度——
`token_used` 只在 `wake.done` 那一刻才有值，超时被代关的 run 更是永远 0。
心跳现在带上每个 run 的累计用量，落这一列，后台（历史页 / 管理端 runs）就能
在 run 未收尾时显示「已经烧了多少」。

口径：**只作进度展示**，不参与预算汇总（预算是 `token_billed`，收尾时写）。
收尾后 `token_*` 是权威值，`token_live` 保留收尾前最后一次心跳的数字，便于对账
「心跳说烧了 X，实际报账 Y」的偏差。

Revision ID: 20261228_run_token_live
Revises: 20261227_role_kind
Create Date: 2026-11-24 19:20:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "20261228_run_token_live"
down_revision: str | None = "20261227_role_kind"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "run_record",
        sa.Column(
            "token_live",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
            comment="心跳上报的本轮进行中累计 token（进度展示，不参与预算）",
        ),
    )


def downgrade() -> None:
    op.drop_column("run_record", "token_live")
