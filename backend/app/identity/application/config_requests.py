"""agent 配置变更申请的使用例（D4：申请-批准）。

三个用例：

- `CreateAgentConfigRequest`：agent 提申请（落 `agent_config_request` 一行 + 发
  `agent.config_requested` 事件），**不改** agent 本身；
- `ApproveAgentConfigRequest`：owner 批准（同事务改 `agent.role` + 带出角色预设订阅 +
  标申请 approved），改完下单闸门就按新角色判；
- `RejectAgentConfigRequest`：owner 拒绝（带理由，不改任何授权）。

状态机（单向，没有「撤回」本期不做）：

    pending ──approve──▶ approved
       └─────reject───▶ rejected

幂等策略（**重复申请返回原单，不做排队**）：同一 agent 的同一个 `kind` 同时只能有一条
pending（库里有部分唯一索引兜底）。说明里再提一次同样的目标 → 直接返回那条 pending
（`created=false`），不新建也不报错；提的是**另一个**目标 → 409，让 agent 先等这条被处理，
或者让 owner 拒掉旧的再来。理由：排队会让「先提的换到 A、后提的换到 B」以 owner 不理解的
顺序落地，而 owner 只有一个注意力；一次只批一件事最不容易出错。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

from app.identity.application.agents import DEFAULT_BUDGET, UpdateAgentProfile
from app.identity.application.preset_subscriptions import ApplyRolePresetSubscriptions
from app.identity.domain.config_requests import (
    KIND_ROLE,
    KINDS,
    STATUS_APPROVED,
    STATUS_PENDING,
    STATUS_REJECTED,
    AgentConfigRequest,
)
from app.identity.domain.ports import IdentityRepositoryPort, RoleCatalogPort
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument, NotFound
from app.shared.kernel.result import ToolResult, ok

EVIDENCE = "identity.agent_config_request（docs/design/strategy-role-account-alignment.md §C）"

#: 理由长度：太短等于没写（owner 要靠它决定批不批），太长说明在写小作文。
REASON_MIN = 4
REASON_MAX = 500


class AgentConfigRequestPort(Protocol):
    async def create(
        self,
        *,
        agent_id: UUID,
        owner_user_id: UUID | None,
        kind: str,
        current: str,
        requested: str,
        reason: str,
        requested_by: str,
        requested_at: datetime,
    ) -> AgentConfigRequest: ...

    async def pending(self, agent_id: UUID, kind: str) -> AgentConfigRequest | None: ...

    async def lock(self, request_id: int) -> AgentConfigRequest | None: ...

    async def list_for_owner(
        self,
        owner_user_id: UUID,
        *,
        status: str | None = None,
        agent_id: UUID | None = None,
        limit: int = 50,
    ) -> list[AgentConfigRequest]: ...

    async def list_for_agent(
        self, agent_id: UUID, *, limit: int = 20
    ) -> list[AgentConfigRequest]: ...

    async def mark(
        self,
        request_id: int,
        *,
        status: str,
        decided_by: str,
        decided_at: datetime,
        note: str | None = None,
        event_id: int | None = None,
    ) -> None: ...


def _normalize(kind: str, target: str, reason: str) -> tuple[str, str, str]:
    kind = (kind or "").strip()
    if kind not in KINDS:
        raise InvalidArgument(
            f"暂不支持申请 {kind or '(空)'}；本期只能申请角色（kind=role）",
            code="agent.config_request.kind_unsupported",
            detail={"kind": kind, "supported": sorted(KINDS)},
        )
    target = (target or "").strip()
    if not target:
        raise InvalidArgument(
            "target 必填（要换成的角色名）",
            code="agent.config_request.target_required",
        )
    reason = (reason or "").strip()
    if len(reason) < REASON_MIN:
        raise InvalidArgument(
            f"reason 必填且至少 {REASON_MIN} 个字：owner 要靠它决定批不批",
            code="agent.config_request.reason_required",
            detail={"min_length": REASON_MIN},
        )
    if len(reason) > REASON_MAX:
        raise InvalidArgument(
            f"reason 不能超过 {REASON_MAX} 个字",
            code="agent.config_request.reason_too_long",
            detail={"max_length": REASON_MAX},
        )
    return kind, target, reason


@dataclass(slots=True)
class CreateAgentConfigRequest:
    """agent 提交配置变更申请（不直接改配置）。"""

    repo: IdentityRepositoryPort
    requests: AgentConfigRequestPort
    catalog: RoleCatalogPort

    async def execute(
        self,
        *,
        agent_id: UUID,
        kind: str,
        target: str,
        reason: str,
    ) -> tuple[AgentConfigRequest, bool]:
        """返回 `(申请, 是否新建)`；重复申请同一个目标时 `created=False`。"""
        kind, target, reason = _normalize(kind, target, reason)
        agent = await self.repo.get_agent(agent_id)
        if agent is None:
            raise NotFound("agent 不存在", code="agent.not_found", detail={"agent_id": agent_id})
        if agent.status != "active":
            raise Forbidden(f"agent 当前状态为 {agent.status}，不能提交申请")
        if agent.owner_user_id is None:
            raise Forbidden(
                "没有 owner 的 agent 不能提交配置变更申请（没有可审批的人）",
                code="agent.config_request.no_owner",
            )
        if agent.role == target:
            raise InvalidArgument(
                f"当前角色已经是「{target}」，不需要申请",
                code="agent.config_request.same_role",
                detail={"role": target},
            )
        if await self.catalog.role_mandate(target) is None:
            raise InvalidArgument(
                f"角色「{target}」不存在或不可见；先用 role_list 看可选角色",
                code="agent.config_request.role_not_found",
                detail={"role": target},
            )

        existing = await self.requests.pending(agent_id, kind)
        if existing is not None:
            if existing.requested == target:
                return existing, False
            raise Conflict(
                f"已有待批申请：换成「{existing.requested}」（#{existing.id}）。"
                "等 owner 处理完再提，或让 owner 拒掉它",
                code="agent.config_request.pending",
                detail={"pending_id": existing.id, "pending_target": existing.requested},
            )

        requested_at = datetime.now(UTC)
        request = await self.requests.create(
            agent_id=agent_id,
            owner_user_id=agent.owner_user_id,
            kind=kind,
            current=agent.role,
            requested=target,
            reason=reason,
            requested_by=f"agent:{agent_id}",
            requested_at=requested_at,
        )
        await self.repo.emit(
            NewEvent(
                type="agent.config_requested",
                subject_type="agent",
                subject_id=str(agent_id),
                payload={
                    "request_id": request.id,
                    "agent_id": str(agent_id),
                    "agent_name": agent.name,
                    "kind": kind,
                    "current": agent.role,
                    "requested": target,
                    "reason": reason,
                    "requested_at": requested_at.isoformat(),
                },
                # 一条申请一个 dedupe_key：用申请 id，重投同一条不会造出第二条事件。
                dedupe_key=f"agent-config-request:{request.id}",
                # `agent:{id}` 是「agent 自己的副作用」，matching 的回灌保护会挡住
                # 60 秒内对同一 agent 的派发——申请本来也不是给 agent 自己的信号。
                origin=f"agent:{agent_id}",
                as_of=requested_at,
            )
        )
        await self.repo.commit()
        return request, True


@dataclass(slots=True)
class ApproveAgentConfigRequest:
    """owner 批准：同事务改 `agent.role` + 带出预设订阅 + 标申请 approved。

    `commit=False` 留给 REST 层：路由里还要落审计，审计和改角色必须在同一个提交里。
    """

    repo: IdentityRepositoryPort
    requests: AgentConfigRequestPort
    catalog: RoleCatalogPort
    presets: ApplyRolePresetSubscriptions | None = None

    async def execute(
        self, request_id: int, *, owner_user_id: UUID, actor: str, commit: bool = True
    ) -> dict[str, Any]:
        request = await self._load_pending(request_id, owner_user_id)
        # 申请审批也是 owner 写入口：agent 已软删（删除是终态）时按不存在处理，
        # 不允许借一条 pending 申请把它改回可用角色。
        if (
            await self.repo.get_agent_by_owner(
                owner_user_id, request.agent_id, include_deleted=False
            )
            is None
        ):
            raise NotFound("agent 不存在", code="agent.not_owned")
        # 24h 内角色可能已被删：批进一个不存在的角色 = 把 agent 的闸门锁死，宁可拒批。
        if await self.catalog.role_mandate(request.requested) is None:
            raise Conflict(
                f"角色「{request.requested}」已不存在，不能批准；请拒绝这条申请或先重建角色",
                code="agent.config_request.role_not_found",
                detail={"request_id": request.id, "role": request.requested},
            )
        update = await UpdateAgentProfile(self.repo, self.catalog).execute(
            agent_id=request.agent_id,
            role=request.requested,
            viewer_user_id=owner_user_id,
            commit=False,
        )
        agent = update.agent
        preset_result: dict[str, Any] | None = None
        if self.presets is not None:
            preset_result = await self.presets.execute(
                agent_id=request.agent_id,
                role=agent.role,
                playbook_id=agent.playbook_id,
                budget=dict(DEFAULT_BUDGET),
            )
        await self.requests.mark(
            request.id,
            status=STATUS_APPROVED,
            decided_by=actor,
            decided_at=datetime.now(UTC),
        )
        if commit:
            await self.repo.commit()
        return {
            "request": {**request.to_payload(), "status": STATUS_APPROVED, "decided_by": actor},
            "agent": {
                "id": str(agent.id),
                "name": agent.name,
                "role": agent.role,
                "owner_user_id": str(agent.owner_user_id) if agent.owner_user_id else None,
            },
            "warnings": list(update.warnings),
            "preset_subscriptions": preset_result,
        }

    async def _load_pending(self, request_id: int, owner_user_id: UUID) -> AgentConfigRequest:
        request = await self.requests.lock(request_id)
        # 别人的申请按「不存在」处理：不能靠 id 探测别人的待批列表。
        if request is None or request.owner_user_id != owner_user_id:
            raise NotFound(
                f"申请 #{request_id} 不存在",
                code="agent.config_request.not_found",
                detail={"request_id": request_id},
            )
        if request.status != STATUS_PENDING:
            raise Conflict(
                f"申请 #{request_id} 已经是 {request.status}，不能重复处理",
                code="agent.config_request.not_pending",
                detail={"request_id": request_id, "status": request.status},
            )
        return request


@dataclass(slots=True)
class RejectAgentConfigRequest:
    """owner 拒绝：只标状态 + 理由，不动授权。"""

    repo: IdentityRepositoryPort
    requests: AgentConfigRequestPort

    async def execute(
        self,
        request_id: int,
        *,
        owner_user_id: UUID,
        actor: str,
        note: str,
        commit: bool = True,
    ) -> dict[str, Any]:
        note = (note or "").strip()
        if not note:
            raise InvalidArgument(
                "拒绝时要写理由：agent 和后来的会话都要知道为什么没批",
                code="agent.config_request.note_required",
            )
        request = await self.requests.lock(request_id)
        if request is None or request.owner_user_id != owner_user_id:
            raise NotFound(
                f"申请 #{request_id} 不存在",
                code="agent.config_request.not_found",
                detail={"request_id": request_id},
            )
        if request.status != STATUS_PENDING:
            raise Conflict(
                f"申请 #{request_id} 已经是 {request.status}，不能重复处理",
                code="agent.config_request.not_pending",
                detail={"request_id": request_id, "status": request.status},
            )
        await self.requests.mark(
            request.id,
            status=STATUS_REJECTED,
            decided_by=actor,
            decided_at=datetime.now(UTC),
            note=note,
        )
        if commit:
            await self.repo.commit()
        return {
            "request": {
                **request.to_payload(),
                "status": STATUS_REJECTED,
                "decided_by": actor,
                "decision_note": note,
            }
        }


@dataclass(slots=True)
class ListAgentConfigRequests:
    """owner 看自己的待批列表（agent 侧看自己提过的）。"""

    requests: AgentConfigRequestPort

    async def for_owner(
        self,
        owner_user_id: UUID,
        *,
        status: str | None = None,
        agent_id: UUID | None = None,
        limit: int = 50,
    ) -> ToolResult:
        rows = await self.requests.list_for_owner(
            owner_user_id, status=status, agent_id=agent_id, limit=limit
        )
        return ok(
            {"requests": [row.to_payload() for row in rows], "count": len(rows)},
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )

    async def for_agent(self, agent_id: UUID, *, limit: int = 20) -> ToolResult:
        rows = await self.requests.list_for_agent(agent_id, limit=limit)
        return ok(
            {"requests": [row.to_payload() for row in rows], "count": len(rows)},
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


__all__ = [
    "KIND_ROLE",
    "AgentConfigRequestPort",
    "ApproveAgentConfigRequest",
    "CreateAgentConfigRequest",
    "ListAgentConfigRequests",
    "RejectAgentConfigRequest",
]
