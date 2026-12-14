"""oms_order 记录最近一次撮合跳过原因与尝试时间（roadmap #17）。

盘口缺失/过期时 matcher 只在本轮 `MatchSummary` 里记 gap 就跳过，订单仍是
`submitted`，agent 侧只能看到「未成交」，分不清「价格没到拦截线」和「撮合根本
没数据可用」。这两列把「最近一次撮合尝试为什么跳过、什么时候试的」落到委托行：

- `last_match_skip`：原因码，与 `docs/trading-engine.md` §八 gap 全表同口径
  （`quote.missing` / `book.stale` / `book.no_fill_in_limit` …）；
- `last_match_at`：写入该原因的撮合轮时刻（`timestamptz`）。

两列都可空，老订单保持 NULL；数据可用的轮次会刷新或清空跳过状态（部分成交
也算数据已恢复），终态由 `Order.enter_terminal` 清空。只给读路径展示，不参与撮合/账务判定，因此不建索引（列表按
`account_id`/`status`/`id` 走既有索引，这两列只随行返回）。
"""
import sqlalchemy as sa

from alembic import op

revision = "20261290_order_skip_visibility"
down_revision = "20261289_board_rank_stale_codes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "oms_order",
        sa.Column("last_match_skip", sa.Text(), nullable=True),
    )
    op.add_column(
        "oms_order",
        sa.Column("last_match_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("oms_order", "last_match_at")
    op.drop_column("oms_order", "last_match_skip")
