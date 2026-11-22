"""task_run (后台任务执行历史)

`docs/admin-console.md` §3.8「执行历史」的底座：调度器的 health 只在进程内存，重启即丢，
支撑不了「按任务筛选 / 分页 / 重跑失败」。每次任务跑（定时 + 手动，采集/matcher 都算）
写一行：先插 `running`，跑完把同一行改成 `ok`/`error`。

append-only 的审计性质：不删行，只有 `running → ok/error` 的状态迁移。

Revision ID: 20261127_taskrun01
Revises: 20261126_watch01
Create Date: 2026-11-22 14:30:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261127_taskrun01"
down_revision: str | None = "20261126_watch01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "task_run",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("task_name", sa.Text(), nullable=False),
        # running / ok / error
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        # schedule（定时）/ manual（后台「立即执行」）
        sa.Column("trigger", sa.Text(), nullable=False),
        # 命名约定 ck_<table>_<name> 自动补前缀，这里只给后缀
        sa.CheckConstraint(
            "status IN ('running', 'ok', 'error')", name="status"
        ),
        sa.CheckConstraint(
            '"trigger" IN (\'schedule\', \'manual\')', name="trigger"
        ),
    )
    op.create_index(
        "ix_task_run_name_started",
        "task_run",
        ["task_name", sa.text("started_at DESC")],
    )


def downgrade() -> None:
    op.drop_index("ix_task_run_name_started", table_name="task_run")
    op.drop_table("task_run")
