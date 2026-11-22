"""后台改 agent 绑定的用例：角色名 / 打法 id 两列都无外键，校验全在 `UpdateAgentBinding`。

口径：
1. `role` 不传 = 不动；传了必须存在（409 `agent.role_not_found`）；
2. `playbook_id` 不传 = 不动（`KEEP`）；传 `None` = 清空；传 id 必须存在（409）；
3. agent 不存在 = 404；空角色名 = 422（角色列 NOT NULL，清空无意义）。
"""

from __future__ import annotations

import pytest

from app.agent.application.admin_binding import (
    KEEP,
    AgentBinding,
    UpdateAgentBinding,
)
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound

BINDING = AgentBinding(agent_id=7, role="章盟主", playbook_id=3)


class FakeRepo:
    def __init__(
        self,
        binding: AgentBinding | None = BINDING,
        *,
        roles: set[str] | None = None,
        playbook_ids: set[int] | None = None,
    ) -> None:
        self.binding = binding
        self.roles = roles if roles is not None else {"章盟主", "赵老哥"}
        self.playbook_ids = playbook_ids if playbook_ids is not None else {3, 9}
        self.saved: list[tuple[int, str, int | None]] = []

    async def get_binding(self, agent_id: int) -> AgentBinding | None:
        if self.binding is None or self.binding.agent_id != agent_id:
            return None
        return self.binding

    async def role_exists(self, name: str) -> bool:
        return name in self.roles

    async def playbook_exists(self, playbook_id: int) -> bool:
        return playbook_id in self.playbook_ids

    async def update_binding(
        self, agent_id: int, *, role: str, playbook_id: int | None
    ) -> AgentBinding:
        self.saved.append((agent_id, role, playbook_id))
        return AgentBinding(agent_id=agent_id, role=role, playbook_id=playbook_id)


async def test_change_role():
    repo = FakeRepo()

    before, after = await UpdateAgentBinding(repo).execute(7, role="赵老哥")

    assert before == BINDING
    assert after.role == "赵老哥"
    assert after.playbook_id == 3  # 没传 playbook_id 就不动
    assert repo.saved == [(7, "赵老哥", 3)]


async def test_change_role_unknown_409():
    repo = FakeRepo()

    with pytest.raises(Conflict) as exc:
        await UpdateAgentBinding(repo).execute(7, role="不存在的人")

    assert exc.value.code == "agent.role_not_found"
    assert not repo.saved


async def test_change_playbook():
    repo = FakeRepo()

    _, after = await UpdateAgentBinding(repo).execute(7, playbook_id=9)

    assert after.playbook_id == 9
    assert after.role == "章盟主"
    assert repo.saved == [(7, "章盟主", 9)]


async def test_change_playbook_unknown_409():
    repo = FakeRepo()

    with pytest.raises(Conflict) as exc:
        await UpdateAgentBinding(repo).execute(7, playbook_id=404)

    assert exc.value.code == "agent.playbook_not_found"
    assert not repo.saved


async def test_clear_playbook():
    repo = FakeRepo()

    _, after = await UpdateAgentBinding(repo).execute(7, playbook_id=None)

    assert after.playbook_id is None
    assert repo.saved == [(7, "章盟主", None)]


async def test_keep_playbook_sentinel():
    repo = FakeRepo()

    _, after = await UpdateAgentBinding(repo).execute(7, role="赵老哥", playbook_id=KEEP)

    assert after.playbook_id == 3


async def test_agent_not_found_404():
    repo = FakeRepo(binding=None)

    with pytest.raises(NotFound) as exc:
        await UpdateAgentBinding(repo).execute(7, role="赵老哥")

    assert exc.value.code == "agent.not_found"


async def test_blank_role_422():
    repo = FakeRepo()

    with pytest.raises(InvalidArgument) as exc:
        await UpdateAgentBinding(repo).execute(7, role="   ")

    assert exc.value.code == "agent.role_required"
