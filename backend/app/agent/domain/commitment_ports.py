"""承诺履约的证据读取端口（以只读为主；由 infrastructure 实现）。

判定本身在 `domain/commitment.py`，这里只把「已落库的轨迹」取出来：
- 每次 occurrence 对应的 agenda 行（trigger_event_id / dispatched_at）
- 按 trigger_event_id 精确绑定的 run（不靠时间接近）
- 这些 run 的 tool_call / tool_result
- 绑定到这些 run 的产物
- 唤醒队列的投递时刻（判断迟到）
- agenda_done / wake_done 的声明

任何一项查不到时返回**空**并让调用方标 `coverage=False`，不要合成「没跑」。

唯一的写操作是 `discard_queued_wakes`：取消 / 替代 / 撤权发生在「事件已投、唤醒尚未
被认领」之间时，把队列里还没认领的唤醒丢掉。它不改承诺、议程或事件事实，只是阻止
一个已经被撤销的旧授权继续唤醒 agent。
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import Protocol
from uuid import UUID

from app.agent.domain.commitment import (
    ArtifactEvidence,
    Commitment,
    CommitmentScope,
    Declaration,
    RunEvidence,
    ToolEvidence,
)
from app.agent.domain.models import AgendaItem


class CommitmentEvidencePort(Protocol):
    async def list_commitment_agenda(self, commitment_id: str) -> list[AgendaItem]: ...

    async def runs_for_triggers(
        self,
        *,
        agent_id: UUID,
        trigger_event_ids: list[int],
        scope: CommitmentScope,
        room_id: int | None = None,
    ) -> list[RunEvidence]: ...

    async def tool_evidence_for_runs(
        self,
        *,
        agent_id: UUID,
        run_ids: list[int],
        self_built_tools: Collection[str] = (),
    ) -> tuple[list[ToolEvidence], dict[int, bool]]:
        """工具事件 + 每个 run 的轨迹是否完整（建了卡就必须有结果）。

        `self_built_tools` 是该 agent 已授权的自建工具名：本地 `tools/<name>.py`
        的 shell 调用只有在名字已授权时才归一成该工具，避免任意命令冒充工具。
        """

    async def artifacts_for_runs(
        self, *, agent_id: UUID, run_ids: list[int]
    ) -> tuple[list[ArtifactEvidence], bool]: ...

    async def wake_delivered_at(self, *, event_ids: list[int]) -> dict[int, datetime]: ...

    async def discard_queued_wakes(self, *, event_ids: list[int]) -> int:
        """把这些事件**尚未认领**的唤醒置为 skipped；返回真正改动的行数。

        已 claimed/running 的唤醒不动：那一轮已经在执行，强行改状态只会制造
        「run 在跑、唤醒却显示没投」的假账。取消后不再放行的是队列里还没被认领的。
        """

    async def listener_last_seen(self, agent_id: UUID) -> datetime | None: ...

    async def declarations_for(
        self,
        *,
        commitment: Commitment,
        agenda_ids: list[int],
        runs: list[RunEvidence],
    ) -> list[Declaration]: ...
