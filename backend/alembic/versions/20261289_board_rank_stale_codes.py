"""名次快照记录「当日哪些代码无行情、按 last_price 估值」（竞赛审计 P2-15 / Orca 跟踪项 109 收尾）。

为什么：停牌 / 退市 / 源里没有行情时，赛事估值**继续按持仓 `last_price`** 计算
（A 股模拟盘赛期短、停牌常见，按 0 计会把人误杀出局——主人定案，见 docs/contest-config.md
「估值口径」），但这份降级必须**显式留痕**而不是静默。结算与冻结榜只读 `leaderboard_snapshot`
（审计 P1-07：不按结算时点实时行情重估），所以「赛末那天的净值里含降级估值」这个事实
只能在收盘作业落快照时一起存下来——不落库，结算回执和冻结榜事后永远追不回来。

存什么：`stale_codes` = 当日该账户**按 `last_price` 而非实时价**估值的股票代码数组，
与快照同行、同交易日。读侧据此还原 `{code}:quote.missing` gap 与行级 `stale` 标记。

代价与兼容：只加一列 `jsonb NOT NULL DEFAULT '[]'::jsonb`，PostgreSQL 11+ 带常量默认值
加列不改写整表（`attmissingval`），持 `ACCESS EXCLUSIVE` 锁但毫秒级完成；存量行读出为 `[]`
（历史快照没有降级记录，等价于「当时没标记」，不回填、不重算历史净值）。不加索引、不加约束。

Revision ID: 20261289_board_rank_stale_codes
Revises: 20261288_board_rank_precision
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "20261289_board_rank_stale_codes"
down_revision: str | None = "20261288_board_rank_precision"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "leaderboard_snapshot",
        sa.Column(
            "stale_codes",
            JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )


def downgrade() -> None:
    # 丢列即丢「哪天的净值含降级估值」这条痕迹；净值本身存在 return_pct/equity 里，不受影响。
    op.drop_column("leaderboard_snapshot", "stale_codes")
