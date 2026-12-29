"""排行榜快照升精度：`return_pct → numeric(9,6)`、`equity → numeric(18,4)`（Orca 跟踪项 109 评审 P2-1）。

为什么：名次排序键（收益率降 → 净值降 → 入场 id 升）在内存里按 6 位收益率排名，
但 `leaderboard_snapshot.return_pct` 是 `numeric(7,4)`、`equity` 是 `numeric(18,2)`。
写入按 6 位、结算读回按 4 位重排，收益率在 4 位下塌成并列的两人会改由净值决定
名次——第一名奖金可能发给与实时榜/快照 `rank` 列不同的另一个人（评审实测：
0.081249 vs 0.081241 落库都变 0.0812）。列精度与 `domain/ranking.py` 的
`RANK_RETURN_STEP`（0.000001）/ `RANK_EQUITY_STEP`（0.0001）逐位对齐后，
写入口径与读回重排名一致。

代价与锁：`ALTER COLUMN TYPE` 在 PostgreSQL 上重写整表并持 `ACCESS EXCLUSIVE`
锁。本表一行 = 一赛事一 agent 一交易日（收盘作业写入），当前量级是数千行、
单次重写毫秒级；上线窗口按常规迁移处理（低峰执行）。不新增索引/约束。

回填：类型加宽，存量值原样保留（历史行仍是旧精度算出的值，不重算）；仅
「已定格未结算」的赛事会在结算时按新键重排名（读路径实时算，见 contest-config）。

Revision ID: 20261288_board_rank_precision
Revises: 20261287_auction_pending_fix
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "20261288_board_rank_precision"
down_revision: str | None = "20261287_auction_pending_fix"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.alter_column(
        "leaderboard_snapshot",
        "return_pct",
        type_=sa.Numeric(9, 6),
        existing_nullable=False,
    )
    op.alter_column(
        "leaderboard_snapshot",
        "equity",
        type_=sa.Numeric(18, 4),
        existing_nullable=False,
    )


def downgrade() -> None:
    # 降档会按 4 位 / 2 位四舍五入，低 2 位精度不可逆——回退前确认无需保留 6 位名次依据。
    op.alter_column(
        "leaderboard_snapshot",
        "return_pct",
        type_=sa.Numeric(7, 4),
        existing_nullable=False,
    )
    op.alter_column(
        "leaderboard_snapshot",
        "equity",
        type_=sa.Numeric(18, 2),
        existing_nullable=False,
    )
