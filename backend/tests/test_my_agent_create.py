"""用户侧建 agent：角色 / 打法 / mandate 三道校验。

口径（与后台 `UpdateAgentBinding` 对齐）：
1. **先校验、后写**：角色或打法不存在时，principal / agent 一行都不能落；
2. **mandate 顺序**：显式值 > 角色 mandate > `settings.default_*`；角色 mandate 里写 0
   视同没写（风控不接受 0 上限）；
3. 打法可留空（`None`），传了就必须存在。

本文件全部用 fake repo 跑用例层，不依赖数据库；真实 SQL 投影由
`SqlRoleCatalog` 的集成路径覆盖。
"""

from __future__ import annotations

from typing import Any

import pytest

from app.core.config import settings
from app.identity.application.agents import CreateAgent
from app.identity.domain.agent_name import DuplicateAgentNameError
from app.identity.domain.models import Agent, AgentStatus, AutoLevel, Mandate, Principal
from app.identity.domain.ports import PlaybookRef
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import Conflict, Forbidden
from tests.identity_fixtures import user_uuid


class RecordingRepo:
    """记录调用参数的 identity 仓储替身：校验失败时计数为 0。"""

    def __init__(self) -> None:
        self.principal_calls = 0
        self.agent_kwargs: dict[str, Any] | None = None
        self.committed = False
        #: 预检口：模拟库里已经活着的同名 agent（软删的不在里面）。
        self.taken_names: set[str] = set()

    async def is_agent_name_taken(self, name: str) -> bool:
        return name in self.taken_names

    async def create_principal(self, *, kind: str, display_name: str) -> Principal:
        self.principal_calls += 1
        return Principal(id=1, kind=kind, display_name=display_name)

    async def create_agent(self, **kwargs: Any) -> Agent:
        self.agent_kwargs = kwargs
        return Agent(
            id=1,
            principal_id=kwargs["principal_id"],
            name=kwargs["name"],
            role=kwargs["role"],
            mandate=Mandate(
                max_position_pct=kwargs["max_position_pct"],
                max_gross_pct=kwargs["max_gross_pct"],
                max_daily_loss_pct=kwargs["max_daily_loss_pct"],
                max_trades_per_day=kwargs["max_trades_per_day"],
            ),
            status=AgentStatus.ACTIVE,
            auto_level=AutoLevel(kwargs["auto_level"]),
            autoexec_enabled=False,
            memory_namespace=kwargs["memory_namespace"],
            playbook_id=kwargs.get("playbook_id"),
            owner_user_id=kwargs.get("owner_user_id"),
        )

    async def commit(self) -> None:
        self.committed = True


class RecordingEvents:
    def __init__(self) -> None:
        self.policies: list[Any] = []

    async def upsert_policy(self, policy: Any) -> None:
        self.policies.append(policy)


RICH_MANDATE: dict[str, Any] = {
    "max_position_pct": 0.35,
    "max_gross_pct": 0.8,
    "max_daily_loss_pct": 0.05,
    "max_trades_per_day": 12,
}


class FakeCatalog:
    def __init__(
        self,
        *,
        roles: dict[str, dict[str, Any]] | None = None,
        playbooks: set[int] | None = None,
        visible: set[int] | None = None,
        allowed: list[str] | None = None,
    ) -> None:
        self.roles = roles if roles is not None else {"稳健打板手": RICH_MANDATE}
        self.playbooks = playbooks if playbooks is not None else {3, 9}
        # `visible=None` = 已存在的都可见；给了集合就只认集合里的（模拟他人私有打法）。
        self.visible = visible
        # `allowed=None` = 角色不限制 allowed_playbooks（[] 在真实适配器里同样是 None）。
        self.allowed = allowed

    async def role_mandate(self, name: str) -> dict[str, Any] | None:
        return self.roles.get(name)

    async def playbook_exists(self, playbook_id: int) -> bool:
        return playbook_id in self.playbooks

    async def playbook_keys(self, playbook_ids: list[int]) -> dict[int, str]:
        # 配置变更事件用：id → 目录 key（这里只造个稳定的假名字）。
        return {pid: f"pb{pid}" for pid in playbook_ids if pid in self.playbooks}

    async def allowed_playbooks(self, name: str) -> list[str] | None:
        return self.allowed

    async def visible_playbooks(
        self,
        playbook_ids: list[int],
        *,
        viewer_user_id: int | None,
        viewer_is_admin: bool = False,
    ) -> dict[int, PlaybookRef]:
        visible = self.visible if self.visible is not None else self.playbooks
        return {
            playbook_id: PlaybookRef(playbook_id=playbook_id, key=f"custom_{playbook_id}")
            for playbook_id in playbook_ids
            if playbook_id in visible
        }


def _use_case(catalog: FakeCatalog | None = None) -> tuple[CreateAgent, RecordingRepo, RecordingEvents]:
    repo = RecordingRepo()
    events = RecordingEvents()
    return CreateAgent(repo, events, catalog or FakeCatalog()), repo, events


async def test_unknown_role_conflicts_before_any_write():
    use_case, repo, _ = _use_case()

    with pytest.raises(Conflict) as excinfo:
        await use_case.execute(name="小打板", role="不存在的角色")

    assert excinfo.value.code == "agent.role_not_found"
    # 校验在建 principal 之前：失败时一条记录都不该留。
    assert repo.principal_calls == 0
    assert repo.agent_kwargs is None
    assert repo.committed is False


async def test_unknown_playbook_conflicts_before_any_write():
    use_case, repo, _ = _use_case()

    with pytest.raises(Conflict) as excinfo:
        await use_case.execute(name="小打板", role="稳健打板手", playbook_id=404)

    assert excinfo.value.code == "agent.playbook_not_found"
    assert repo.principal_calls == 0
    assert repo.agent_kwargs is None


async def test_duplicate_name_conflicts_before_any_write():
    """串行重名：预检直接 409 `agent.name_taken`，不建 principal、不落库。"""
    use_case, repo, _ = _use_case()
    repo.taken_names.add("小打板")

    with pytest.raises(Conflict) as excinfo:
        await use_case.execute(name="小打板", role="稳健打板手")

    error = excinfo.value
    assert error.code == "agent.name_taken"
    assert error.http_status == 409
    assert error.detail == {"name": "小打板"}
    assert "已被占用" in error.message
    assert repo.principal_calls == 0
    assert repo.agent_kwargs is None
    assert repo.committed is False


async def test_duplicate_name_conflicts_across_owners():
    """名字全局唯一（不限 owner）：别的用户占着的名字，本用户也建不了。"""
    use_case, repo, _ = _use_case()
    repo.taken_names.add("小打板")

    with pytest.raises(Conflict) as excinfo:
        await use_case.execute(
            name="小打板", role="稳健打板手", owner_user_id=user_uuid(999161)
        )

    assert excinfo.value.code == "agent.name_taken"
    assert repo.principal_calls == 0


class RacingRepo(RecordingRepo):
    """模拟并发窗口：预检时名字还没被占，INSERT 撞唯一索引。"""

    async def create_agent(self, **kwargs: Any) -> Agent:
        self.agent_kwargs = kwargs
        raise DuplicateAgentNameError


async def test_concurrent_duplicate_name_maps_to_same_conflict():
    """并发兜底：repository 抛 domain 信号，用例对外仍是同一个 409，不是 500。"""
    repo = RacingRepo()
    events = RecordingEvents()
    use_case = CreateAgent(repo, events, FakeCatalog())

    with pytest.raises(Conflict) as excinfo:
        await use_case.execute(name="小打板", role="稳健打板手")

    assert excinfo.value.code == "agent.name_taken"
    assert excinfo.value.http_status == 409
    assert excinfo.value.detail == {"name": "小打板"}
    # 撞约束的那次尝试之后没有提交、没有 upsert 订阅（事务已回滚）。
    assert repo.committed is False
    assert events.policies == []


async def test_mandate_comes_from_selected_role():
    use_case, repo, _ = _use_case()

    await use_case.execute(name="小打板", role="稳健打板手")

    assert repo.agent_kwargs is not None
    assert repo.agent_kwargs["max_position_pct"] == RICH_MANDATE["max_position_pct"]
    assert repo.agent_kwargs["max_gross_pct"] == RICH_MANDATE["max_gross_pct"]
    assert repo.agent_kwargs["max_daily_loss_pct"] == RICH_MANDATE["max_daily_loss_pct"]
    assert repo.agent_kwargs["max_trades_per_day"] == RICH_MANDATE["max_trades_per_day"]


async def test_missing_role_fields_fall_back_to_settings():
    catalog = FakeCatalog(roles={"半成品": {"max_position_pct": 0.3, "max_trades_per_day": 0}})
    use_case, repo, _ = _use_case(catalog)

    await use_case.execute(name="小打板", role="半成品")

    assert repo.agent_kwargs is not None
    assert repo.agent_kwargs["max_position_pct"] == 0.3
    # 角色里写 0 等于没写：风控不接受 0 上限，走 settings 兜底。
    assert repo.agent_kwargs["max_gross_pct"] == settings.default_max_gross_pct
    assert repo.agent_kwargs["max_daily_loss_pct"] == settings.default_max_daily_loss_pct
    assert repo.agent_kwargs["max_trades_per_day"] == settings.default_max_trades_per_day


async def test_explicit_values_override_role_mandate():
    use_case, repo, _ = _use_case()

    await use_case.execute(
        name="小打板",
        role="稳健打板手",
        max_position_pct=0.1,
        max_gross_pct=0.4,
        max_daily_loss_pct=0.01,
        max_trades_per_day=2,
    )

    assert repo.agent_kwargs is not None
    assert repo.agent_kwargs["max_position_pct"] == 0.1
    assert repo.agent_kwargs["max_gross_pct"] == 0.4
    assert repo.agent_kwargs["max_daily_loss_pct"] == 0.01
    assert repo.agent_kwargs["max_trades_per_day"] == 2


async def test_playbook_id_is_persisted():
    use_case, repo, _ = _use_case()

    agent = await use_case.execute(name="小打板", role="稳健打板手", playbook_id=3)

    assert repo.agent_kwargs is not None
    assert repo.agent_kwargs["playbook_id"] == 3
    assert agent.playbook_id == 3


# ---------------------------------------------------------------------------
# 改绑定：角色/打法换选（UpdateAgentProfile）
# ---------------------------------------------------------------------------


class ProfileRepo:
    """只够 UpdateAgentProfile 用的仓储替身：记录是否真的落库。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.committed = False
        self.emitted: list[NewEvent] = []

    async def get_agent(self, agent_id: int) -> Agent:
        return Agent(
            id=agent_id,
            principal_id=1,
            name="小打板",
            role="稳健打板手",
            mandate=Mandate(
                max_position_pct=0.2,
                max_gross_pct=0.6,
                max_daily_loss_pct=0.03,
                max_trades_per_day=8,
            ),
            status=AgentStatus.ACTIVE,
            auto_level=AutoLevel.L0,
            autoexec_enabled=False,
            memory_namespace=f"agent-{agent_id}",
            playbook_id=3,
            owner_user_id=7,
        )

    async def update_agent_profile(self, agent_id: int, **kwargs: Any) -> Agent:
        self.calls.append({"agent_id": agent_id, **kwargs})
        return await self.get_agent(agent_id)

    async def emit(self, event: NewEvent) -> bool:
        """派发口径的桩（item 288 片2）：真实现走 `PublishEvent`，这里只记录。"""
        self.emitted.append(event)
        return True

    async def commit(self) -> None:
        self.committed = True


def _update_use_case(catalog: FakeCatalog | None = None):  # type: ignore[no-untyped-def]
    from app.identity.application.agents import UpdateAgentProfile

    repo = ProfileRepo()
    return UpdateAgentProfile(repo, catalog or FakeCatalog()), repo  # type: ignore[arg-type]


async def test_update_agent_rejects_unknown_playbook_before_write():
    use_case, repo = _update_use_case()

    with pytest.raises(Conflict) as excinfo:
        await use_case.execute(agent_id=1, playbook_id=404)

    assert excinfo.value.code == "agent.playbook_not_found"
    assert repo.calls == []
    assert repo.committed is False


async def test_update_agent_sets_playbook_id():
    use_case, repo = _update_use_case()

    await use_case.execute(agent_id=1, playbook_id=9)

    assert repo.calls[0]["playbook_id"] == 9
    assert repo.calls[0]["clear_playbook"] is False
    assert repo.committed is True


async def test_update_agent_can_clear_playbook_binding():
    use_case, repo = _update_use_case()

    await use_case.execute(agent_id=1, playbook_id=None)

    assert repo.calls[0]["playbook_id"] is None
    assert repo.calls[0]["clear_playbook"] is True
    assert repo.committed is True


async def test_update_agent_can_toggle_autoexec():
    use_case, repo = _update_use_case()

    await use_case.execute(agent_id=1, autoexec_enabled=True)

    assert repo.calls[0]["autoexec_enabled"] is True
    assert repo.committed is True


# ---------------------------------------------------------------------------
# 多打法（item 122）：主打法只有一个，附加是整组替换的参考清单
# ---------------------------------------------------------------------------


class LinkRepo(ProfileRepo):
    """在 ProfileRepo 上补附加关联表：记录最后一次整组替换的结果。"""

    def __init__(self) -> None:
        super().__init__()
        self.additional_calls: list[list[int]] = []

    async def replace_additional_playbooks(
        self, agent_id: int, playbook_ids: Any
    ) -> None:
        self.additional_calls.append(list(playbook_ids))


def _link_use_case(catalog: FakeCatalog | None = None) -> tuple[Any, LinkRepo]:
    from app.identity.application.agents import UpdateAgentProfile

    repo = LinkRepo()
    return UpdateAgentProfile(repo, catalog or FakeCatalog()), repo  # type: ignore[arg-type]


async def test_additional_excludes_main_and_dedupes():
    use_case, repo = _link_use_case(FakeCatalog(playbooks={3, 9, 11}))

    result = await use_case.execute(agent_id=1, additional_playbook_ids=[3, 9, 9, 11])

    # 主 3 被剔除；9 重复只留一份
    assert repo.additional_calls == [[9, 11]]
    assert any("主打法 3" in warning for warning in result.warnings)
    assert repo.committed is True


async def test_additional_only_update_does_not_touch_main():
    use_case, repo = _link_use_case()

    await use_case.execute(agent_id=1, additional_playbook_ids=[9])

    assert repo.additional_calls == [[9]]
    # 只改附加：不能顺手把主写回去/清掉
    assert "playbook_id" not in repo.calls[0]
    assert "clear_playbook" not in repo.calls[0]


async def test_additional_hidden_raises_403_before_write():
    catalog = FakeCatalog(playbooks={3, 9, 11}, visible={9})
    use_case, repo = _link_use_case(catalog)

    with pytest.raises(Forbidden) as excinfo:
        await use_case.execute(agent_id=1, additional_playbook_ids=[9, 11])

    assert excinfo.value.code == "strategy.playbook_not_visible"
    assert excinfo.value.detail == {"playbook_ids": [11]}
    assert repo.calls == []
    assert repo.additional_calls == []
    assert repo.committed is False


async def test_additional_empty_list_clears_links():
    use_case, repo = _link_use_case()

    result = await use_case.execute(agent_id=1, additional_playbook_ids=[])

    assert repo.additional_calls == [[]]
    assert result.warnings == ()
    assert repo.committed is True


async def test_additional_outside_allowed_playbooks_only_warns():
    catalog = FakeCatalog(playbooks={3, 9}, allowed=["preset_breakout"])
    use_case, repo = _link_use_case(catalog)

    result = await use_case.execute(agent_id=1, additional_playbook_ids=[9])

    assert repo.additional_calls == [[9]]
    assert any("allowed_playbooks" in warning for warning in result.warnings)
