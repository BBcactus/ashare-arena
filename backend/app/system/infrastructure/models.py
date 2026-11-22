"""system 领域持久化模型：任务执行历史 `task_run`（`docs/data-model.md` §7）。

只此一张表：任务清单与最近一次健康记录都在进程内存（`DataScheduler.health()`），
落库的只有「执行历史」，用于后台按任务筛选 / 分页 / 复盘失败。
append-only：只有 `running → ok/error` 的状态迁移，不删不改（`docs/observability.md`）。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, Index, Integer, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.infra.columns import ID, TEXT, TZ
from app.shared.infra.db import Base


class TaskRunRow(Base):
    """一次任务执行（定时或手动触发）。"""

    __tablename__ = "task_run"
    __table_args__ = (
        Index("ix_task_run_name_started", "task_name", text("started_at DESC")),
        CheckConstraint("status IN ('running', 'ok', 'error')", name="status"),
        CheckConstraint(
            '"trigger" IN (\'schedule\', \'manual\')', name="trigger"
        ),
    )

    id: Mapped[int] = mapped_column(ID, primary_key=True, autoincrement=True)
    task_name: Mapped[str] = mapped_column(TEXT, nullable=False)
    status: Mapped[str] = mapped_column(TEXT, nullable=False)  # running/ok/error
    started_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(TZ)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    result: Mapped[dict | list | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(TEXT)
    trigger: Mapped[str] = mapped_column(TEXT, nullable=False)  # schedule/manual
