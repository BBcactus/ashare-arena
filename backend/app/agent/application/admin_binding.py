"""后台改 agent 的「角色 + 打法」绑定（`docs/admin-console.md` §3.2）。

`Agent.role` 存角色**名字**（TEXT）、`Agent.playbook_id` 存打法 **id**（INT），
两列都没有外键，所以「绑的这个角色/打法还在不在」只能在写入时查一次——
校验放在这里，仓储只管读存在性、写两列。

三个取值语义要分清（前端弹窗「不设角色 / 不绑定」依赖它）：

- `role=None`：不动角色（角色列 NOT NULL，不能置空）；
- `playbook_id=KEEP`：不动打法；
- `playbook_id=None`：**清空**打法绑定；
- `playbook_id=<int>`：绑定并校验存在。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Protocol
from uuid import UUID

from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound

#: `playbook_id` 的「不动」哨兵：None 已经被「清空」占用了。
KEEP: Final = object()


@dataclass(frozen=True, slots=True)
class AgentBinding:
    """绑定现状（before / after 都用这一份，审计的 detail 直接取它）。"""

    agent_id: UUID
    role: str
    playbook_id: int | None


class AgentBindingPort(Protocol):
    async def get_binding(self, agent_id: UUID) -> AgentBinding | None: ...

    async def role_exists(self, name: str) -> bool: ...

    async def playbook_exists(self, playbook_id: int) -> bool: ...

    async def update_binding(
        self, agent_id: UUID, *, role: str, playbook_id: int | None
    ) -> AgentBinding: ...


class UpdateAgentBinding:
    """校验 + 写入；返回 (before, after) 给 api 层落审计。"""

    def __init__(self, repo: AgentBindingPort) -> None:
        self._repo = repo

    async def execute(
        self,
        agent_id: UUID,
        *,
        role: str | None = None,
        playbook_id: int | None | object = KEEP,
    ) -> tuple[AgentBinding, AgentBinding]:
        before = await self._repo.get_binding(agent_id)
        if before is None:
            raise NotFound(f"agent {agent_id} 不存在", code="agent.not_found")

        next_role = before.role
        if role is not None:
            name = role.strip()
            if not name:
                raise InvalidArgument("角色名不能为空；不想改就别传 role", code="agent.role_required")
            if not await self._repo.role_exists(name):
                raise Conflict(f"角色 {name} 不存在", code="agent.role_not_found", detail={"role": name})
            next_role = name

        next_playbook = before.playbook_id
        if playbook_id is not KEEP:
            if playbook_id is not None:
                if not isinstance(playbook_id, int):  # 防 api 层传字符串 id 混进来
                    raise InvalidArgument("playbook_id 必须是整数或 null", code="agent.playbook_invalid")
                if not await self._repo.playbook_exists(playbook_id):
                    raise Conflict(
                        f"打法 {playbook_id} 不存在",
                        code="agent.playbook_not_found",
                        detail={"playbook_id": playbook_id},
                    )
            next_playbook = playbook_id  # None 就是清空

        after = await self._repo.update_binding(
            agent_id, role=next_role, playbook_id=next_playbook
        )
        return before, after


__all__ = ["KEEP", "AgentBinding", "AgentBindingPort", "UpdateAgentBinding"]
