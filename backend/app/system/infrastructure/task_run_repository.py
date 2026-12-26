"""`task_run` 读写适配器（`app.system.domain.task` 的两个端口）。

- `SqlTaskRunRecorder`：给调度器 / 撮合循环用。任务在后台 asyncio 任务里跑，没有请求级
  session，所以自己 `session_scope()` 开短事务；**写失败只记日志**，绝不把异常抛回任务本身。
- `SqlTaskRunStore`：给后台「执行历史」标签页用，注入请求级 session，只读。
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.events.domain.timeouts import TaskKind, TimeoutPolicy
from app.shared.infra.db import session_scope
from app.shared.kernel.pagination import clamp, page_meta
from app.shared.kernel.time import now_cn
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
#: 启动时回收孤儿 running 行的最小年龄：默认取分档配置里的 task_run 档
#: （`core/config.py` 的 `TASK_TIMEOUT_TIERS`），这里只是没人注入时的兜底
ORPHAN_RUN_AFTER = timedelta(hours=2)

SessionScope = Callable[[], AbstractAsyncContextManager[AsyncSession]]


def orphan_run_after_for(policy: TimeoutPolicy) -> timedelta:
    """孤儿 running 行的年龄阈值 = 超时分档里的 `task_run` 档。

    采集任务正常是秒级到分钟级；跑到「采集档上限」还没收尾，肯定是上一个进程死在里面了。
    回收点（`DataScheduler.start` 的 `abandon_running`）与配置都从这里取，别在调用点写死。
    """
    return timedelta(seconds=policy.cap_for(TaskKind.TASK_RUN))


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

    def __init__(
        self,
        scope: SessionScope = session_scope,
        *,
        orphan_run_after: timedelta | None = None,
    ) -> None:
        self._scope = scope
        #: 孤儿 running 行的年龄阈值（来自超时分档，`task_run` 那一档）
        self._orphan_run_after = orphan_run_after or ORPHAN_RUN_AFTER

    @property
    def orphan_run_after(self) -> timedelta:
        """生效的孤儿阈值（启动日志与测试读它，确认取的是配置而不是兜底常量）。"""
        return self._orphan_run_after

    async def started(
        self, task_name: str, *, trigger: str, started_at: datetime
    ) -> int | None:
        # A10-P2：显式 commit 成功后，`return` 仍要穿过 `session_scope.__aexit__` 的
        # 收尾 await（db.py:84 `await session.commit()`）——取消/异常落在那里时行已
        # 提交、id 却交不出调用方；不收口就挂 running 等启动/周期 `abandon_running`
        # （进程存活时最长 2h 阈值 + 30min 扫描间隔，管理台一直显示「正在跑」）。
        # 口径：行已落 → 当场 best-effort 收口；CancelledError 不吞，收口后继续传播。
        run_id: int | None = None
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
                run_id = int(row.id)
        except asyncio.CancelledError:
            await self._close_started_orphan(
                run_id, error="CancelledError: started() 提交后收尾被取消，recorder 就地收口"
            )
            raise
        except Exception:
            logger.exception("task_run 落库失败（任务照跑）：%s", task_name)
            await self._close_started_orphan(
                run_id, error="started() 提交后收尾报错，recorder 就地收口"
            )
            return None
        return run_id

    async def _close_started_orphan(self, run_id: int | None, *, error: str) -> None:
        """收口「行已提交但调用方拿不到句柄」的 running 行（best-effort，A10-P2）。

        `run_id is None` 时显式 commit 未成功、本就无行可收。收口写自身失败分两条路
        （十二轮 G12-2 按代码实况改准）：普通异常（连接已断等）被 `except Exception`
        接住 → 记日志，转交 `abandon_running`（启动 `older_than=0` / 周期默认阈值）兜底；
        二次取消**不被接住**——`CancelledError` 是 `BaseException` 子类，`except Exception`
        拦不住它，本条日志不会打出、取消直接继续向上传播，行同样由 `abandon_running` 收。
        两条路都不改变调用方的取消/异常语义。
        """
        if run_id is None:
            return
        try:
            async with self._scope() as session:
                await session.execute(
                    update(TaskRunRow)
                    .where(TaskRunRow.id == run_id, TaskRunRow.status == RUN_RUNNING)
                    .values(
                        status=RUN_ERROR,
                        finished_at=now_cn(),
                        duration_ms=None,
                        error=_short_error(error),
                    )
                )
                await session.commit()
        except Exception:
            logger.exception(
                "task_run started 收口失败（转交启动/周期 abandon_running 兜底）：run_id=%s",
                run_id,
            )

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

    async def abandon_running(
        self,
        *,
        finished_at: datetime,
        older_than: timedelta | None = None,
        reason: str = "进程重启：上一轮任务未收尾，按中断处理",
    ) -> int:
        """把上一个进程遗留的 running 行收尾成 error，返回处理行数。

        进程被 kill / 重启时 `_record_end` 不会执行，行会永远停在 running
        （2026-11-23 `kline-daily` 三条 running 就是这么来的）。启动时扫一遍：
        只动 `started_at < finished_at - older_than` 的行——给够余量，既不误伤
        另一实例正在跑的长任务，也能把孤儿收干净。

        阈值默认取分档里的 `task_run` 档（`core/config.py`）。先 select 再 update，
        是为了把每条的**任务类型 / 实际跑了多久 / 用的上限**写进回收日志——只按
        rowcount 记一句，调档时看不出是哪种任务被误收。
        """
        # 注意 `older_than` 可能是 `timedelta(0)`（启动回收）——用 `or` 会把它当成没传，
        # 悄悄退回默认阈值，孤儿照旧挂到默认档。必须显式判 None。
        limit = self._orphan_run_after if older_than is None else older_than
        cutoff = finished_at - limit
        error = _short_error(
            f"{reason}（kind={TaskKind.TASK_RUN.value}，上限 {int(limit.total_seconds())}s）"
        )
        try:
            async with self._scope() as session:
                orphans = (
                    await session.execute(
                        select(
                            TaskRunRow.id,
                            TaskRunRow.task_name,
                            TaskRunRow.started_at,
                        ).where(
                            TaskRunRow.status == RUN_RUNNING,
                            TaskRunRow.started_at < cutoff,
                        )
                    )
                ).all()
                abandoned = 0
                if orphans:
                    result = await session.execute(
                        update(TaskRunRow)
                        .where(
                            TaskRunRow.status == RUN_RUNNING,
                            TaskRunRow.id.in_([row.id for row in orphans]),
                        )
                        .values(
                            status=RUN_ERROR,
                            finished_at=finished_at,
                            duration_ms=None,
                            error=error,
                        )
                    )
                    abandoned = int(result.rowcount or 0)
                await session.commit()
            for row in orphans:
                elapsed = max(0.0, (finished_at - row.started_at).total_seconds())
                logger.warning(
                    "回收孤儿 task_run：run_id=%s task=%s kind=%s 实际=%.0fs 上限=%ds",
                    row.id,
                    row.task_name,
                    TaskKind.TASK_RUN.value,
                    elapsed,
                    int(limit.total_seconds()),
                )
            return abandoned
        except Exception:
            logger.exception("回收孤儿 task_run 失败（不影响启动）")
            return 0

    async def successful_results_since(
        self, *, since: datetime
    ) -> dict[str, Any] | None:
        """`since` 之后每个任务最近一次 ok 的 result（启动补跑去重用）。

        PostgreSQL 的 `DISTINCT ON (task_name)` 直接取每组按 `started_at` 排序的第一行，
        不用把当天全部成功记录读进内存再挑。读失败返回 None（调用方不能把它当成
        「今天没跑过」，否则会回到重启全量采集）。
        """
        try:
            async with self._scope() as session:
                rows = (
                    await session.execute(
                        select(TaskRunRow.task_name, TaskRunRow.result)
                        .where(
                            TaskRunRow.status == RUN_OK,
                            TaskRunRow.started_at >= since,
                        )
                        .distinct(TaskRunRow.task_name)
                        .order_by(
                            TaskRunRow.task_name,
                            TaskRunRow.started_at.desc(),
                            TaskRunRow.id.desc(),
                        )
                    )
                ).all()
            return {name: result for name, result in rows}
        except Exception:
            logger.exception(
                "读取 %s 之后的 task_run 成功记录失败（启动补跑暂停，等下一轮重试）",
                since.isoformat(),
            )
            return None

    async def successful_result_variants(
        self, *, since: datetime, task_names: Sequence[str]
    ) -> dict[str, list[Any]] | None:
        """`since` 之后这些任务的**全部** ok 结果（新→旧）。读失败返回 None。"""
        if not task_names:
            return {}
        try:
            async with self._scope() as session:
                rows = (
                    await session.execute(
                        select(TaskRunRow.task_name, TaskRunRow.result)
                        .where(
                            TaskRunRow.status == RUN_OK,
                            TaskRunRow.started_at >= since,
                            TaskRunRow.task_name.in_(list(task_names)),
                        )
                        .order_by(
                            TaskRunRow.task_name,
                            TaskRunRow.started_at.desc(),
                            TaskRunRow.id.desc(),
                        )
                    )
                ).all()
            variants: dict[str, list[Any]] = {name: [] for name in task_names}
            for name, result in rows:
                variants.setdefault(name, []).append(result)
            return variants
        except Exception:
            logger.exception(
                "读取 %s 之后周更任务的 task_run 记录失败（周更补跑暂停，等下一轮重试）",
                since.isoformat(),
            )
            return None

    async def attempt_times_since(
        self, *, since: datetime, task_names: Sequence[str]
    ) -> dict[str, list[datetime]] | None:
        """`since` 之后这些任务的全部尝试（ok + error）开始时间（新→旧）。读失败返回 None。"""
        if not task_names:
            return {}
        try:
            async with self._scope() as session:
                rows = (
                    await session.execute(
                        select(TaskRunRow.task_name, TaskRunRow.started_at)
                        .where(
                            TaskRunRow.status.in_((RUN_OK, RUN_ERROR)),
                            TaskRunRow.started_at >= since,
                            TaskRunRow.task_name.in_(list(task_names)),
                        )
                        .order_by(
                            TaskRunRow.task_name,
                            TaskRunRow.started_at.desc(),
                            TaskRunRow.id.desc(),
                        )
                    )
                ).all()
            attempts: dict[str, list[datetime]] = {name: [] for name in task_names}
            for name, started_at in rows:
                attempts.setdefault(name, []).append(started_at)
            return attempts
        except Exception:
            logger.exception(
                "读取 %s 之后周更任务的尝试次数失败（周更补跑暂停，等下一轮重试）",
                since.isoformat(),
            )
            return None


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
