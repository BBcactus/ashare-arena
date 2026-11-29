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
from uuid import UUID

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

# 运行时状态：重建成本为零，硬删软删都清。默认按 `agent_id` 定位。
RUNTIME_TABLES: tuple[str, ...] = (
    "pairing_code",
    "apikey",
    "agent_account_binding",
    "bridge_channel",
    "wake_policy",
    "subscription_skip",
    "wake_queue",
    "principal_session",
)

# 少数运行时表没有 `agent_id`，只能经 agent 的 principal 间接归属（item 151）。
# `apikey` 是唯一一张：`agent.principal_id` 有唯一约束（一个 agent 一个 principal），
# 所以按 principal 删等价于按 agent 删，不会波及别人的 key。早先按 `apikey.agent_id`
# 删，列不存在直接 ProgrammingError → DELETE 接口 500。
PRINCIPAL_KEYED_TABLES: tuple[str, ...] = ("apikey",)

# 按 `agent_id` 直接定位的那部分运行时表。
AGENT_KEYED_RUNTIME_TABLES: tuple[str, ...] = tuple(
    name for name in RUNTIME_TABLES if name not in PRINCIPAL_KEYED_TABLES
)


@dataclass(frozen=True, slots=True)
class AgentPurgeReport:
    """删除预览：`counts` 只列非零表，`has_history` 决定删除走哪条路。"""

    has_history: bool
    counts: dict[str, int]

    def to_payload(self) -> dict[str, Any]:
        return {"has_history": self.has_history, "counts": dict(self.counts)}


@dataclass(frozen=True, slots=True)
class AgentExposure:
    """删除前的在途盘点：这个 agent 还能不能立刻删。

    agent 能动的资金账户有三类，漏一类就会漏拦：自己名下的比赛账户
    （`capital_account.owner_agent_id`）、绑定给它且在用的账户
    （`agent_account_binding` 未撤销）、挂在它自己 principal 下的账户
    （`capital_account.principal_id`）。只要这些账户上还有
    **非零持仓**或**未完成委托**，删除就必须拒绝——不拒绝的后果是账户失去操作者，
    钱和票留在库里没人能平，而清除绑定行会让它连归属都找不到。

    语义与真实券商销户一致：**先平仓、撤单，再删**。
    """

    account_count: int
    position_count: int
    open_order_count: int

    @property
    def blocked(self) -> bool:
        return self.position_count > 0 or self.open_order_count > 0

    def to_payload(self) -> dict[str, Any]:
        return {
            "blocked": self.blocked,
            "account_count": self.account_count,
            "position_count": self.position_count,
            "open_order_count": self.open_order_count,
        }


class AgentPurgePort(Protocol):
    async def inspect(self, agent_id: UUID) -> AgentPurgeReport: ...
    async def open_exposure(self, agent_id: UUID, principal_id: UUID) -> AgentExposure: ...
    async def purge_runtime(self, agent_id: UUID, principal_id: UUID) -> int: ...
    async def purge_owned(self, agent_id: UUID) -> int: ...
    async def hard_delete(self, agent_id: UUID) -> None: ...
