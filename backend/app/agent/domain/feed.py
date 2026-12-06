"""「我的 agent」只读数据面：事件 / 行动 两类分页数据的 port（`docs/my-agent.md` §3）。

与 `history.py` 的分工：

| 端口 | 视角 | 数据 |
|---|---|---|
| `AgentHistoryPort` | 一条混合时间线 | `run_record ∪ event`，给「历史记录」用 |
| `AgentEventPort` | 只要事件 | `event`（关于它的 + 投递给它的），可按类别过滤 |
| `AgentActionPort` | 只看「它做了什么」 | `run_record` + 唤醒原因 + 这一轮的产出（note / plan / agenda） |

日记（note）与记忆（desk/plan/agenda）走 `AgentRepositoryPort` 已有方法，不在这里重复定义。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from app.shared.events.domain.models import EventRecord, RunRecord


@dataclass(frozen=True, slots=True)
class ActionEntry:
    """一轮执行 + 它为什么开始 + 这一轮里产出了什么。

    `outputs` 是这一轮时间窗内落库的 note / plan / agenda——「决策留痕」；
    时间窗取 `[started_at, ended_at]`，未收尾的运行取到下一轮开始为止。
    """

    run: RunRecord
    trigger: EventRecord | None = None
    outputs: tuple[dict[str, Any], ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class SkipEntry:
    """一条「看见了但没叫醒」的事件 + 落表的原因（冷却/静默/预算/合并…）。

    只覆盖发布时写进 `subscription_skip` 的七种原因；未订阅、定向排除、级别上限
    和赛内收敛当时不落表，历史无从补，视图里也不假装知道。
    """

    event: EventRecord
    reason: str


class AgentEventPort(Protocol):
    """按 agent 分页读事件（时间倒序）。"""

    async def page_events(
        self,
        agent_id: UUID,
        *,
        offset: int,
        limit: int,
        type_prefixes: Sequence[str] | None = None,
        exclude_prefixes: Sequence[str] | None = None,
    ) -> tuple[list[EventRecord], int]:
        """`type_prefixes` 是事件类型前缀（如 `("trading.", "risk.")`），None = 不过滤。

        `exclude_prefixes` 给「系统」这类兜底分类用：它没有专属前缀，等于排除其它全部前缀。
        """
        ...


class AgentActionPort(Protocol):
    """按 agent 分页读运行账，并把每轮的产出挂到对应那一轮上。"""

    async def page_actions(
        self, agent_id: UUID, *, offset: int, limit: int
    ) -> tuple[list[ActionEntry], int]: ...

    async def page_skips(
        self,
        agent_id: UUID,
        *,
        limit: int,
        event_type: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[SkipEntry]:
        """没叫醒这个 agent 的事件（`subscription_skip` 里落表的原因）。

        `event_type` 支持精确类型或 `域.*` 前缀；`since` / `until` 是左闭右闭区间，
        按事件的**发布时刻**（`event.created_at`，即跳过发生的时刻）过滤，不是 `as_of`。
        """
        ...
