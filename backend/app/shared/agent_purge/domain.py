"""agent 清理的端口与三张表清单。

删除 agent 走两条路（见 `identity.application.agents.DeleteAgent`）：

- **没有历史**（下列三张清单都没行）→ 硬删：`agent` 行物理删除，名字可再用；
- **有历史** → 软删：`agent.deleted_at` 置位、状态 `disabled`，历史原样保留。

清单分三类，只有前两类影响分流判定：

- `HISTORY_TABLES`：agent 的决策与产出（**存在即软删**）；
- `OWNED_TABLES`：只属于该 agent 的私有 role / playbook（硬删时清掉；不参与分流，
  因为它们是配置而不是行为记录）；
- `RUNTIME_TABLES`：可以重建的运行时状态（凭据、绑定、唤醒队列），**两条路都清**。

`audit_log` 与 `event` 故意不在任何清单里：它们是 append-only 的审计与事件流，
删除 agent 之后仍要能回答"谁在什么时候做了什么"。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

# 决策与产出：存在任何一行，这次删除就必须走软删。
HISTORY_TABLES: tuple[str, ...] = (
    "agent_record",
    "run_record",
    "oms_order",
    "note",
    "plan",
    "watch_item",
    "contest_entry",
    "agenda_item",
    "desk",
    "chat_message",
    "chat_room_member",
    "agent_conversation",
    "risk_breaker",
)

# agent 私有的配置：role 与 playbook 的 `agent_id` 为 NULL 表示预设/公共，不能碰。
OWNED_TABLES: tuple[str, ...] = ("role", "playbook")

# 运行时状态：重建成本为零，硬删软删都清。
RUNTIME_TABLES: tuple[str, ...] = (
    "pairing_code",
    "apikey",
    "agent_account_binding",
    "bridge_channel",
    "wake_policy",
    "wake_queue",
    "principal_session",
)


@dataclass(frozen=True, slots=True)
class AgentPurgeReport:
    """删除预览：`counts` 只列非零表，`has_history` 决定删除走哪条路。"""

    has_history: bool
    counts: dict[str, int]

    def to_payload(self) -> dict[str, Any]:
        return {"has_history": self.has_history, "counts": dict(self.counts)}


class AgentPurgePort(Protocol):
    async def inspect(self, agent_id: int) -> AgentPurgeReport: ...
    async def purge_runtime(self, agent_id: int) -> int: ...
    async def purge_owned(self, agent_id: int) -> int: ...
    async def hard_delete(self, agent_id: int) -> None: ...
