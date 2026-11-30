"""agent 配置变更申请（D4：申请-批准，而不是 agent 自己改）。

**为什么不让 agent 自己换角色**：角色决定「能不能交易、能用哪些工具、账户额度多少」，
是 owner 的授权边界。agent 察觉「我需要交易权限」是一等信号，但落不落地由 owner 拍板——
所以 agent 只能**申请**，平台把申请落一条事件 + 一行待批记录，owner 在「我的 Agent」批准后
才真正改 `agent.role`。

**为什么是一张表而不是只发事件**：事件是通知与审计，状态要能被 owner 列表查询、能防重复
申请、能在批准后标成 approved。事件流不能当队列用（没有「这条批过了」的可写状态）。

本期只有 `kind="role"`：`kind` 字段留着，后续「换打法 / 调额度」按同一套状态机加枚举即可，
不改表结构。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

#: 本期唯一支持的申请类型。
KIND_ROLE = "role"
#: 允许的 kind 全集（扩展位：加新类型时只改这里 + 各用例的落地分支）。
KINDS: frozenset[str] = frozenset({KIND_ROLE})

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUSES: frozenset[str] = frozenset({STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED})


@dataclass(frozen=True, slots=True)
class AgentConfigRequest:
    """一条申请。`current` 是**申请那一刻**的角色快照，用于审批页展示「从哪换到哪」。"""

    id: int
    agent_id: UUID
    #: 申请创建时 agent 的归属人快照：审批只由当时的 owner 做（agent 过户后旧申请不给新人批）。
    owner_user_id: UUID | None
    kind: str
    current: str
    requested: str
    reason: str
    status: str
    requested_at: datetime
    requested_by: str
    decided_at: datetime | None = None
    decided_by: str | None = None
    decision_note: str | None = None
    #: 落库事件 id（`agent.config_requested`），方便从申请直接跳审计/事件。
    event_id: int | None = None
    #: 列表展示用的 agent 名（仓储 JOIN 带出；单条用例里可能为 None）。
    agent_name: str | None = None

    @property
    def is_pending(self) -> bool:
        return self.status == STATUS_PENDING

    def to_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "agent_id": str(self.agent_id),
            "owner_user_id": str(self.owner_user_id) if self.owner_user_id else None,
            "kind": self.kind,
            "current": self.current,
            "requested": self.requested,
            "reason": self.reason,
            "status": self.status,
            "requested_at": self.requested_at.isoformat(),
            "requested_by": self.requested_by,
            "decided_at": self.decided_at.isoformat() if self.decided_at else None,
            "decided_by": self.decided_by,
            "decision_note": self.decision_note,
            "event_id": self.event_id,
            "agent_name": self.agent_name,
        }


__all__ = [
    "KINDS",
    "KIND_ROLE",
    "STATUSES",
    "STATUS_APPROVED",
    "STATUS_PENDING",
    "STATUS_REJECTED",
    "AgentConfigRequest",
]
