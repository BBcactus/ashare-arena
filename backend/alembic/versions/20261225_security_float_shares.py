"""security_float_shares: `securities` 补流通股本（换手率的分母）

为什么加这一列：换手率 = 当日成交量 / 流通股本，`kline_daily` 只有成交量，`securities`
没有流通股本，所以 `/market/ranking` 的换手率列一直只能打上游（roadmap #11）。补上这列后，
盘后排行可以整表读库，换手率在库内算。

两列而不是一列：`float_shares` 是股本快照，`float_shares_as_of` 是**采到这个快照的交易日**。
股本不是每天变（送转/解禁才变），但派生它的流通市值/价格每天都在变；把快照日一起存下来，
对账时能回答「这个分母是哪天采的」，也免得把采集日误当成除权日。

上游取值口径（不是 f84）：东财 `clist/get` 的 f84/f85 是**小单净流入/小单净占比**，
只有 `stock/get` 的 f84/f85 才是总股本/流通股本（逐只 5900 次请求不可行）。所以这里用
clist 的 f21 流通市值 ÷ f2 最新价 派生，实测与 `stock/get` 的 f85 逐位一致。

Revision ID: 20261225_security_float_shares
Revises: 20261225_contest_prompt
Create Date: 2026-11-24 17:10:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "20261225_security_float_shares"
down_revision: str | None = "20261225_contest_prompt"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "securities",
        sa.Column("float_shares", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "securities",
        sa.Column("float_shares_as_of", sa.Date(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("securities", "float_shares_as_of")
    op.drop_column("securities", "float_shares")
