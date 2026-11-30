"""Daily leaderboard snapshot (item 377).

每日排行快照。每个交易日收盘作业算完当日名次后落一行
`UNIQUE(contest_id, agent_id, trade_date)`；`contest.rank_moved` 的基线取同一 agent 最近一行
做前后对比，跨过阈值（默认 ±3 名）才发名次变化事件。首日没有基线，所以首日不发名次变化。

只存「名次 + 收益率 + 净值」三个 derived 值，不存持仓/成交明细；明细仍由当日
`contest.rival_action` 的成交额信号与排行榜接口实时算。
"""
import sqlalchemy as sa

from alembic import op

revision = "20261258_leaderboard_snapshot"
down_revision = "20261257_candidate_concepts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "leaderboard_snapshot",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.Column("contest_id", sa.BigInteger(), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("return_pct", sa.Numeric(7, 4), nullable=False),
        sa.Column("equity", sa.Numeric(18, 2), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "contest_id",
            "agent_id",
            "trade_date",
            name="uq_leaderboard_snapshot_day",
        ),
    )
    op.create_index(
        "ix_leaderboard_snapshot_agent",
        "leaderboard_snapshot",
        ["agent_id"],
    )
    op.create_index(
        "ix_leaderboard_snapshot_contest_day",
        "leaderboard_snapshot",
        ["contest_id", "trade_date"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_leaderboard_snapshot_contest_day", table_name="leaderboard_snapshot"
    )
    op.drop_index("ix_leaderboard_snapshot_agent", table_name="leaderboard_snapshot")
    op.drop_table("leaderboard_snapshot")
