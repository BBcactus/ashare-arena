"""Role/Playbook 分享：私有 → 分享后可见、但仍只有作者能改（不连库）。

口径（`docs/agent-cycle-and-arena.md` §二）：`source=agent` 的行默认只对创建者可见；
作者 `shared=true` 之后**所有人可见可选用**，`shared` 只放宽「可见」不放宽「可改」，
所以别人拿到之后 GET 200、PUT/DELETE 仍然 403。
"""
from __future__ import annotations

from typing import Any

import pytest

from app.agent.api import mcp_server
from app.shared.kernel.errors import Forbidden, InvalidArgument, NotFound
from app.strategy.application.playbooks import (
    GetPlaybook,
    ListPlaybooks,
    SetPlaybookShared,
    UpdatePlaybook,
)
from app.strategy.application.roles import DeleteRole, GetRole, ListRoles, SetRoleShared
from tests.test_strategy_playbooks import FakePlaybookRepository, _preset_playbook
from tests.test_strategy_roles import MANDATE, FakeRoleRepository, _preset_role

AUTHOR = 7
OTHER = 8


def _private_role(**overrides: Any) -> Any:
    """用户私有的 agent 来源角色：归属 user，shared 与 visibility 同步。"""
    shared = bool(overrides.pop("shared", False))
    return _preset_role(
        source="agent",
        agent_id=AUTHOR,
        user_id=AUTHOR,
        visibility="public" if shared else "private",
        shared=shared,
        **overrides,
    )


def _private_playbook(**overrides: Any) -> Any:
    """用户私有的 agent 来源打法：归属 AUTHOR，shared 与 visibility 同步。"""
    shared = bool(overrides.pop("shared", False))
    return _preset_playbook(
        key="agent_mine",
        source="agent",
        agent_id=AUTHOR,
        user_id=AUTHOR,
        visibility="public" if shared else "private",
        shared=shared,
        **overrides,
    )


# ------------------------------------------------------------------ Role


async def test_private_role_invisible_to_others() -> None:
    repo = FakeRoleRepository([_private_role()])
    with pytest.raises(NotFound):
        await GetRole(repo).execute("稳健打板手", viewer_user_id=OTHER)


async def test_shared_role_visible_to_others_with_full_content() -> None:
    repo = FakeRoleRepository([_private_role(shared=True)])
    result = await GetRole(repo).execute("稳健打板手", viewer_user_id=OTHER)
    role = result.fact["role"]
    assert role["shared"] is True
    assert role["source"] == "agent"
    assert role["mandate"] == MANDATE
    assert role["agent_id"] == AUTHOR


async def test_list_shows_shared_but_not_private() -> None:
    repo = FakeRoleRepository(
        [
            _private_role(name="秘密角色", shared=False),
            _private_role(name="分享角色", shared=True),
        ]
    )
    mine = await ListRoles(repo).execute(viewer_user_id=OTHER)
    assert [item["name"] for item in mine.fact["items"]] == ["分享角色"]


async def test_author_shares_and_retracts() -> None:
    repo = FakeRoleRepository([_private_role()])
    shared = await SetRoleShared(repo).execute("稳健打板手", shared=True, actor_user_id=AUTHOR)
    assert shared.fact["changed"] is True
    assert shared.fact["role"]["shared"] is True
    assert repo.items[0].visibility == "public"

    # 分享后别人能看到
    await GetRole(repo).execute("稳健打板手", viewer_user_id=OTHER)

    retracted = await SetRoleShared(repo).execute(
        "稳健打板手", shared=False, actor_user_id=AUTHOR
    )
    assert retracted.fact["changed"] is True
    with pytest.raises(NotFound):
        await GetRole(repo).execute("稳健打板手", viewer_user_id=OTHER)


async def test_share_is_idempotent() -> None:
    repo = FakeRoleRepository([_private_role(shared=True)])
    result = await SetRoleShared(repo).execute("稳健打板手", shared=True, actor_user_id=AUTHOR)
    assert result.fact["changed"] is False
    assert result.fact["role"]["shared"] is True


async def test_others_shared_role_is_read_only() -> None:
    repo = FakeRoleRepository([_private_role(shared=True)])
    with pytest.raises(Forbidden) as exc:
        await SetRoleShared(repo).execute("稳健打板手", shared=False, actor_user_id=OTHER)
    assert exc.value.http_status == 403
    with pytest.raises(Forbidden):
        await DeleteRole(repo).execute("稳健打板手", actor_user_id=OTHER)
    assert repo.items[0].visibility == "public"


async def test_sharing_private_role_not_found_for_others() -> None:
    """他人的私有角色：分享开关也按「不存在」处理，不泄露名字。"""
    repo = FakeRoleRepository([_private_role()])
    with pytest.raises(NotFound) as exc:
        await SetRoleShared(repo).execute("稳健打板手", shared=True, actor_user_id=OTHER)
    assert exc.value.code == "strategy.role.not_found"


async def test_sharing_preset_role_is_422() -> None:
    repo = FakeRoleRepository([_preset_role()])
    with pytest.raises(InvalidArgument) as exc:
        await SetRoleShared(repo).execute("稳健打板手", shared=True, actor_user_id=AUTHOR)
    assert exc.value.code == "strategy.share.not_private"
    assert exc.value.http_status == 422
    assert repo.items[0].shared is False


# ------------------------------------------------------------------ Playbook


async def test_private_playbook_invisible_to_others() -> None:
    repo = FakePlaybookRepository([_private_playbook()])
    with pytest.raises(NotFound):
        await GetPlaybook(repo).execute("agent_mine", viewer_user_id=OTHER)
    listed = await ListPlaybooks(repo).execute(viewer_user_id=OTHER)
    assert listed.fact["count"] == 0


async def test_shared_playbook_visible_and_still_read_only() -> None:
    repo = FakePlaybookRepository([_private_playbook()])
    shared = await SetPlaybookShared(repo).execute("agent_mine", shared=True, actor_user_id=AUTHOR)
    assert shared.fact["changed"] is True
    assert shared.fact["playbook"]["shared"] is True

    detail = await GetPlaybook(repo).execute("agent_mine", viewer_user_id=OTHER)
    assert detail.fact["playbook"]["template"]["mode"] == "daban"
    listed = await ListPlaybooks(repo).execute(viewer_user_id=OTHER)
    assert [item["key"] for item in listed.fact["items"]] == ["agent_mine"]

    # 可见 ≠ 可改：别人的分享条目改不了
    with pytest.raises(Forbidden):
        await UpdatePlaybook(repo).execute(
            "agent_mine", description="我改一下", actor_user_id=OTHER
        )
    with pytest.raises(Forbidden):
        await SetPlaybookShared(repo).execute("agent_mine", shared=False, actor_user_id=OTHER)


async def test_sharing_preset_playbook_is_422() -> None:
    repo = FakePlaybookRepository([_preset_playbook()])
    with pytest.raises(InvalidArgument) as exc:
        await SetPlaybookShared(repo).execute("daban", shared=True, actor_user_id=AUTHOR)
    assert exc.value.code == "strategy.share.not_private"


async def test_playbook_share_idempotent() -> None:
    repo = FakePlaybookRepository([_private_playbook(shared=True)])
    result = await SetPlaybookShared(repo).execute("agent_mine", shared=True, actor_user_id=AUTHOR)
    assert result.fact["changed"] is False


# ------------------------------------------------------------------ MCP


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    box: dict[str, Any] = {}

    async def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        box.update(method=method, path=path, **kwargs)
        return {"fact": {"ok": True}, "gap": None, "evidence": "stub", "as_of": None}

    monkeypatch.setattr(mcp_server, "_request", fake_request)
    return box


async def test_mcp_role_share_puts_flag(captured: dict[str, Any]) -> None:
    await mcp_server.role_share("我的角色", True)
    assert captured == {
        "method": "PUT",
        "path": "/api/v1/strategy/roles/我的角色/share",
        "json": {"shared": True},
    }


async def test_mcp_playbook_share_puts_flag(captured: dict[str, Any]) -> None:
    await mcp_server.playbook_share("agent_mine", False)
    assert captured == {
        "method": "PUT",
        "path": "/api/v1/strategy/playbooks/agent_mine/share",
        "json": {"shared": False},
    }
