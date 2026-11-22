"""`task_run` 读写适配器（`app.system.domain.task` 的两个端口）。

- `SqlTaskRunRecorder`：给调度器 / 撮合循环用。任务在后台 asyncio 任务里跑，没有请求级
  session，所以自己 `session_scope()` 开短事务；**写失败只记日志**，绝不把异常抛回任务本身。
- `SqlTaskRunStore`：给后台「执行历史」标签页用，注入请求级 session，只读。
"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.infra.db import session_scope
from app.shared.kernel.pagination import clamp, page_meta
from app.system.domain.task import (
    RUN_ERROR,
    RUN_OK,
    RUN_RUNNING,
    TaskRunRecord,
)
from app.system.infrastructure.models import TaskRunRow

logger = logging.getLogger(__name__)

ERROR_TEXT_LIMIT = 1000
RESULT_REPR_LIMIT = 500

SessionScope = Callable[[], AbstractAsyncContextManager[AsyncSession]]


def _jsonable(value: Any) -> Any:
    """结果列必须是 JSON 可序列化的：转不动就退化成字符串摘要，别丢整条历史。"""
    if value is None:
        return None
    try:
        return json.loads(json.dumps(value, default=str, ensure_ascii=False))
    except (TypeError, ValueError):  # pragma: no cover - 防御性兜底
        return {"repr": str(value)[:RESULT_REPR_LIMIT]}


def _short_error(error: str | None) -> str | None:
    if error is None:
        return None
    return error if len(error) <= ERROR_TEXT_LIMIT else f"{error[:ERROR_TEXT_LIMIT]}…"


def _record(row: TaskRunRow) -> TaskRunRecord:
    return TaskRunRecord(
        id=row.id,
        task_name=row.task_name,
        status=row.status,
        trigger=row.trigger,
        started_at=row.started_at,
        finished_at=row.finished_at,
        duration_ms=row.duration_ms,
        result=row.result,
        error=row.error,
    )


class SqlTaskRunRecorder:
    """写 `task_run`：先插 running，跑完 update 成 ok/error（同一行，不插两行）。"""

    def __init__(self, scope: SessionScope = session_scope) -> None:
        self._scope = scope

    async def started(
        self, task_name: str, *, trigger: str, started_at: datetime
    ) -> int | None:
        try:
            async with self._scope() as session:
                row = TaskRunRow(
                    task_name=task_name,
                    status=RUN_RUNNING,
                    trigger=trigger,
                    started_at=started_at,
                )
                session.add(row)
                await session.commit()
                return int(row.id)
        except Exception:
            logger.exception("task_run 落库失败（任务照跑）：%s", task_name)
            return None

    async def finished(
        self,
        run_id: int | None,
        *,
        ok: bool,
        finished_at: datetime,
        duration_ms: float | None,
        result: Any = None,
        error: str | None = None,
    ) -> None:
        if run_id is None:
            return
        try:
            async with self._scope() as session:
                await session.execute(
                    update(TaskRunRow)
                    .where(TaskRunRow.id == run_id)
                    .values(
                        status=RUN_OK if ok else RUN_ERROR,
                        finished_at=finished_at,
                        duration_ms=(
                            round(duration_ms) if duration_ms is not None else None
                        ),
                        result=_jsonable(result) if ok else None,
                        error=None if ok else _short_error(error),
                    )
                )
                await session.commit()
        except Exception:
            logger.exception("task_run 收尾落库失败（任务照跑）：run_id=%s", run_id)


class SqlTaskRunStore:
    """读执行历史：按任务筛选 + 服务端分页（`started_at desc`）。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_runs(
        self, *, task_name: str | None, page: int, page_size: int
    ) -> tuple[list[TaskRunRecord], dict[str, int]]:
        count_stmt = select(func.count()).select_from(TaskRunRow)
        if task_name:
            count_stmt = count_stmt.where(TaskRunRow.task_name == task_name)
        total = int((await self._session.execute(count_stmt)).scalar_one())

        safe_page, safe_size = clamp(page, page_size)
        meta = page_meta(safe_page, safe_size, total)
        stmt = select(TaskRunRow)
        if task_name:
            stmt = stmt.where(TaskRunRow.task_name == task_name)
        stmt = (
            stmt.order_by(TaskRunRow.started_at.desc(), TaskRunRow.id.desc())
            .offset((meta["page"] - 1) * safe_size)
            .limit(safe_size)
        )
        rows = (await self._session.execute(stmt)).scalars()
        return [_record(row) for row in rows], meta
