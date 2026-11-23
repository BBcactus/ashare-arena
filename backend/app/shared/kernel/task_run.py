"""任务执行历史的跨领域契约（`task_run` 表 + 写入口）。

为什么放在 shared kernel：撮合循环（trading）与采集调度（system）都要往同一张
`task_run` 写「这一轮跑了什么」，两边都依赖它，但它不属于任何一方的业务规则。
任务清单、暂停语义、下一次执行时间仍归 `app.system.domain.task`。

`TaskRunWriterPort` 的实现方必须自己吞掉写库异常（历史写失败不能拖垮任务本身）。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Protocol

# 任务名里的撮合循环（不是 DataScheduler 注册的 job）
MATCHER_TASK_NAME = "matcher"

RUN_RUNNING = "running"
RUN_OK = "ok"
RUN_ERROR = "error"
RUN_STATUSES = (RUN_RUNNING, RUN_OK, RUN_ERROR)

TRIGGER_SCHEDULE = "schedule"
TRIGGER_MANUAL = "manual"
TRIGGERS = (TRIGGER_SCHEDULE, TRIGGER_MANUAL)


class TaskRunWriterPort(Protocol):
    """执行历史写入：先记 running，跑完把同一行改成 ok/error。"""

    async def started(
        self, task_name: str, *, trigger: str, started_at: datetime
    ) -> int | None: ...

    async def finished(
        self,
        run_id: int | None,
        *,
        ok: bool,
        finished_at: datetime,
        duration_ms: float | None,
        result: Any = None,
        error: str | None = None,
    ) -> None: ...

    async def abandon_running(
        self, *, finished_at: datetime, older_than: timedelta | None = None
    ) -> int:
        """把上个进程遗留的 running 行收尾成 error（返回处理行数）。

        **启动时传 `older_than=timedelta(0)`**：那一刻没有别的实例在跑，所有 running
        行都是孤儿，不该按年龄等着；`older_than=None` 走实现的默认阈值（2 小时），
        只用于进程活着时的周期兜底（任务被静默取消、没走收尾）。
        """
        ...
