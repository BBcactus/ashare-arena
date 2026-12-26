"""任务执行历史的跨领域契约（`task_run` 表 + 写入口）。

为什么放在 shared kernel：撮合循环（trading）与采集调度（system）都要往同一张
`task_run` 写「这一轮跑了什么」，两边都依赖它，但它不属于任何一方的业务规则。
任务清单、暂停语义、下一次执行时间仍归 `app.system.domain.task`。

`TaskRunWriterPort` 的实现方必须自己吞掉写库异常（历史写失败不能拖垮任务本身），
但**不得吞 `CancelledError`**——「行已提交、句柄未交出去」就被取消的窗口按
`started` 的契约就地收口后再传播取消（A10-P2）。
"""
from __future__ import annotations

from collections.abc import Sequence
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
    ) -> int | None:
        """记一条 `running` 行，返回 run_id。

        None = 调用方拿不到句柄，按「无需动作」处理（十二轮 G12-4）：实现可能已按
        下述契约当场收口该行，**不得**据此推断库里必然无行；也**不必**替实现补收——
        真要补，兜底点是 `abandon_running`，不是调用方自己猜行号。

        实现方契约（A10-P2）：若行已提交、句柄却因取消/异常交不出，实现必须把
        该行当场收成终态（best-effort；收口写自身失败就记日志，最终由
        `abandon_running` 兜底），不得让台账悬着 running 行；`CancelledError`
        收口后继续传播，不许吞。
        """
        ...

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

    async def successful_results_since(
        self, *, since: datetime
    ) -> dict[str, Any] | None:
        """`since` 之后每个任务**最近一次成功**的 result（task_name → result）。

        调度器启动时用它恢复「今天已成功跑过」集合，避免每次重启都把当天时点已过的
        任务重跑一遍。同一任务有多条成功记录时取 `started_at` 最新的一条。

        返回 None = 读取失败（无法确认哪些任务跑过）。调用方必须按「未知」处理并
        跳过自动补跑，不能把读取失败当成「今天什么都没跑」——那正好会触发全量采集。
        """
        ...

    async def successful_result_variants(
        self, *, since: datetime, task_names: Sequence[str]
    ) -> dict[str, list[Any]] | None:
        """`since` 之后这些任务的**全部**成功结果（按 `started_at` 从新到旧）。

        周更门禁用：判定的是「本周内是否存在一次完整成功」，而不是「最近一次是否成功」——
        先完整成功、后手动 partial 不能被后者遮住。只取 weekly 任务的名字，量很小。
        返回 None = 读取失败，调用方按「未知」处理。
        """
        ...

    async def attempt_times_since(
        self, *, since: datetime, task_names: Sequence[str]
    ) -> dict[str, list[datetime]] | None:
        """`since` 之后这些任务的**全部**尝试（`ok` + `error`）开始时间（新→旧）。

        周更「今天已尝试几次」用：`error` 行没有 result，但同样占用当天的尝试次数；
        重启后必须从 `task_run` 恢复，否则每天重启一次就能绕过每日上限。
        只看 `ok` / `error`：`running` 是本进程或孤儿行，由 `abandon_running` 收尾后再计。
        返回 None = 读取失败，调用方按「未知」处理。
        """
        ...
