"""sector_flow_recon: 板块资金「本地 Σ成分股 vs 上游」影子对拍留档

为什么要有这张表：板块资金即将从「等 15:40 采上游」改成「本地按成分股求和、盘中 5 分钟
一次」，切换前得先证明两套口径同源。PoC（`docs/proposal-sector-flow-local.md`）只在
11-19 一天上验过：496 个行业板块符号一致率 100%、相对误差中位数 3.8e-8。要靠每日对拍把
「一天运气好」变成「连续 5 天都干净」，才敢让读路径默认走本地值。

设计取向（为什么不建明细表）：
- 只留 `(trade_date, kind)` 一行汇总 + 最多 20 个异常板块明细，5 个交易日滚动保留，行数
  上限 10 行/天 × 5 天 = 50 行，不会无限增长；
- 明细存 `details` jsonb 而不是一天一万行，是因为它的唯一用途是「切换信心 + 出问题时看
  哪几个板块偏了」，不是可查询的历史明细（真要看，上游 `sector_flow_daily` 和
  `stock_flow` 都在）；
- 幂等靠主键 `(trade_date, kind)`：同日重跑覆盖，`prune` 由对拍用例自己调
  （`keep_recon_days`），不靠外部定时清理。

Revision ID: 20261224_sector_flow_recon
Revises: 20261217_margin_trade_daily
Create Date: 2026-11-24 14:20:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy import inspect
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261224_sector_flow_recon"
down_revision: str | None = "20261217_margin_trade_daily"
branch_labels = None
depends_on = None


def _offline() -> bool:
    """`alembic upgrade --sql` 没有可反省的连接（MockConnection），只能按规范前态直出语句。"""
    return bool(op.get_context().as_sql)


def upgrade() -> None:
    # 迁移可能被重复执行（本地开发常跑两次），已存在就跳过，与其它 revision 的 inspect 守卫一致；
    # 离线 SQL 没有可反省的连接，直接生成建表语句（幂等判断只在连库执行时做）。
    if not _offline() and inspect(op.get_bind()).has_table("sector_flow_recon"):
        return
    op.create_table(
        "sector_flow_recon",
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("boards", sa.Integer(), server_default="0", nullable=False),
        sa.Column("compared", sa.Integer(), server_default="0", nullable=False),
        sa.Column("mismatched", sa.Integer(), server_default="0", nullable=False),
        sa.Column("skipped_no_members", sa.Integer(), server_default="0", nullable=False),
        sa.Column("skipped_dynamic", sa.Integer(), server_default="0", nullable=False),
        sa.Column("skipped_missing", sa.Integer(), server_default="0", nullable=False),
        sa.Column("max_rel_diff", sa.Numeric(precision=18, scale=10), nullable=True),
        sa.Column("median_rel_diff", sa.Numeric(precision=18, scale=10), nullable=True),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "ingested_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("trade_date", "kind"),
    )
    op.create_index(
        "ix_sector_flow_recon_date", "sector_flow_recon", ["trade_date"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_sector_flow_recon_date", table_name="sector_flow_recon")
    op.drop_table("sector_flow_recon")
