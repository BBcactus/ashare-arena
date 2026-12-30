"""strategy Role 用例单测：mandate 区间、软校验 warning、冲突与预设保护（不连库）。"""
from __future__ import annotations

from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest

from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument, NotFound
from app.strategy.application.roles import (
    CreateRole,
    DeleteRole,
    GetRole,
    ListRoles,
    RoleReference,
    UpdateRole,
)
from app.strategy.domain.errors import RoleNameConflict
from app.strategy.domain.models import DEFAULT_MANDATE, Role, is_visible_to_user

MANDATE: dict[str, Any] = {
    "max_position_pct": 0.20,
    "max_gross_pct": 0.60,
    "max_daily_loss_pct": 0.03,
    "max_trades_per_day": 8,
}


class FakeMandateDefaults:
    """假的「初始配额」来源：模拟配置中心 risk.default.* 的行（空 dict = 空表）。"""

    def __init__(self, overrides: dict[str, Any] | None = None) -> None:
        self.overrides = dict(overrides or {})

    async def get_mandate_defaults(self) -> dict[str, Any]:
        return dict(self.overrides)


class FakeRoleRepository:
    def __init__(self, items: list[Role] | None = None) -> None:
        self.items = list(items or [])

    async def list(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        visible_to_user_id: int | None = None,
        include_private: bool = False,
    ) -> list[Role]:
        return [
            item
            for item in self.items
            if (status is None or item.status == status)
            and (source is None or item.source == source)
            and (
                include_private
                or is_visible_to_user(
                    source=item.source,
                    owner_user_id=item.user_id,
                    viewer_user_id=visible_to_user_id,
                    visibility=item.visibility,
                )
            )
        ]

    async def get(self, name: str) -> Role | None:
        return next((item for item in self.items if item.name == name), None)

    async def create(self, role: Role) -> Role:
        self.items.append(role)
        return role

    async def update(self, current_name: str, **fields: Any) -> Role:
        index = next(i for i, item in enumerate(self.items) if item.name == current_name)
        updated = replace(self.items[index], **fields)
        self.items[index] = updated
        return updated

    async def delete(self, name: str) -> None:
        self.items = [item for item in self.items if item.name != name]

    async def set_shared(self, name: str, shared: bool) -> Role:
        index = next(i for i, item in enumerate(self.items) if item.name == name)
        updated = replace(
            self.items[index],
            shared=shared,
            visibility="public" if shared else "private",
        )
        self.items[index] = updated
        return updated


class FakeRoleReferences:
    """假的 agent 引用表：`agents` 就是「还有谁在这个角色上」。"""

    def __init__(
        self, agents: list[RoleReference] | None = None, *, role_name: str | None = None
    ) -> None:
        self.agents = list(agents or [])
        self.role_name = role_name
        self.renamed: list[tuple[str, str]] = []

    async def list_agents(self, role_name: str) -> list[RoleReference]:
        if self.role_name is None or role_name == self.role_name:
            return list(self.agents)
        return []

    async def rename(self, old_name: str, new_name: str) -> int:
        self.renamed.append((old_name, new_name))
        return len(self.agents)


def _preset_role(**overrides: Any) -> Role:
    base = Role(
        name="稳健打板手",
        mandate=dict(MANDATE),
        allowed_playbooks=["daban", "shouban"],
        style="只在主线题材上打板",
        horizon="1d",
        source="preset",
    )
    return replace(base, **overrides)


async def test_list_returns_selectable_roles() -> None:
    repo = FakeRoleRepository([_preset_role()])
    result = await ListRoles(repo).execute(status="active")
    assert result.fact["count"] == 1
    item = result.fact["items"][0]
    assert item["name"] == "稳健打板手"
    assert item["mandate"] == MANDATE
    assert item["allowed_playbooks"] == ["daban", "shouban"]


async def test_get_missing_role_404() -> None:
    with pytest.raises(NotFound) as exc:
        await GetRole(FakeRoleRepository()).execute("不存在")
    assert exc.value.code == "strategy.role.not_found"


async def test_create_custom_role_normalizes_mandate() -> None:
    repo = FakeRoleRepository()
    result = await CreateRole(repo).execute(
        name="自定义低吸",
        mandate={**MANDATE, "max_position_pct": "0.15"},
        allowed_playbooks=["low_absorb", "low_absorb"],
        forbidden=["ST", "次新"],
        style=" 左侧试探 ",
        horizon="5d",
    )
    role = result.fact["role"]
    assert role["source"] == "user"
    assert "capital" not in role["mandate"]
    assert role["mandate"]["max_position_pct"] == 0.15
    assert role["allowed_playbooks"] == ["low_absorb"]
    assert role["forbidden"] == ["ST", "次新"]
    assert role["style"] == "左侧试探"
    assert result.fact["warnings"] == []


BRIEF = {
    "persona": "谨慎的老手，先看风险再谈收益",
    "buy_logic": "主线题材首封、封单比 >= 3% 才打",
    "sell_logic": "炸板两次走；次日不连板走",
    "risk_discipline": "单票不超过 20%，日亏 3% 停手",
    "notes": "不碰 ST 与次新",
}


async def test_create_role_brief_round_trip() -> None:
    result = await CreateRole(FakeRoleRepository()).execute(
        name="自定义", mandate=MANDATE, brief=dict(BRIEF)
    )
    assert result.fact["role"]["brief"] == BRIEF


async def test_create_role_brief_drops_unknown_keys_and_empty_sections() -> None:
    result = await CreateRole(FakeRoleRepository()).execute(
        name="自定义",
        mandate=MANDATE,
        brief={"persona": "  老手  ", "buy_logic": "   ", "not_a_section": "丢弃"},
    )
    assert result.fact["role"]["brief"] == {"persona": "老手"}


async def test_create_role_brief_all_empty_is_null() -> None:
    result = await CreateRole(FakeRoleRepository()).execute(
        name="自定义", mandate=MANDATE, brief={}
    )
    assert result.fact["role"]["brief"] is None


@pytest.mark.parametrize(
    "brief",
    [
        {"persona": 123},
        {"sell_logic": ["不是字符串"]},
        {"notes": "x" * 2001},
        "不是对象",
    ],
)
async def test_create_role_rejects_malformed_brief(brief: Any) -> None:
    with pytest.raises(InvalidArgument) as exc:
        await CreateRole(FakeRoleRepository()).execute(
            name="自定义", mandate=MANDATE, brief=brief
        )
    assert exc.value.code == "strategy.brief.invalid"


async def test_update_role_brief_only_keeps_other_fields() -> None:
    repo = FakeRoleRepository([_preset_role()])
    result = await UpdateRole(repo).execute(
        "稳健打板手", brief={"notes": "只改说明"}, actor_is_admin=True
    )
    role = result.fact["role"]
    assert role["brief"] == {"notes": "只改说明"}
    assert role["style"] == "只在主线题材上打板"
    assert role["mandate"] == MANDATE


async def test_update_role_omitted_brief_keeps_existing() -> None:
    repo = FakeRoleRepository([_preset_role(brief=dict(BRIEF))])
    result = await UpdateRole(repo).execute(
        "稳健打板手", style="新风格", actor_is_admin=True
    )
    assert result.fact["role"]["brief"] == BRIEF


async def test_update_role_brief_can_be_cleared() -> None:
    repo = FakeRoleRepository([_preset_role(brief=dict(BRIEF))])
    result = await UpdateRole(repo).execute("稳健打板手", brief=None, actor_is_admin=True)
    assert result.fact["role"]["brief"] is None


async def test_create_role_tags_round_trip_and_normalized() -> None:
    """tags 去空格/去空串/去重保序；超长元素丢弃并给 warning（软校验）。"""
    result = await CreateRole(FakeRoleRepository()).execute(
        name="自定义",
        mandate=MANDATE,
        tags=[" 游资 ", "", "打板", "游资", "x" * 33],
    )
    role = result.fact["role"]
    assert role["tags"] == ["游资", "打板"]
    assert len(result.fact["warnings"]) == 1
    assert "32" in result.fact["warnings"][0]


@pytest.mark.parametrize("tags", [{"游资": 1}, "游资,打板", [1, 2], [None]])
async def test_create_role_rejects_malformed_tags(tags: Any) -> None:
    with pytest.raises(InvalidArgument) as exc:
        await CreateRole(FakeRoleRepository()).execute(
            name="自定义", mandate=MANDATE, tags=tags
        )
    assert exc.value.code == "strategy.role.invalid_tags"


async def test_update_role_tags_omitted_keeps_existing_and_empty_clears() -> None:
    repo = FakeRoleRepository([_preset_role(tags=["游资", "打板"])])
    kept = await UpdateRole(repo).execute("稳健打板手", style="新风格", actor_is_admin=True)
    assert kept.fact["role"]["tags"] == ["游资", "打板"]
    replaced = await UpdateRole(repo).execute("稳健打板手", tags=["趋势"], actor_is_admin=True)
    assert replaced.fact["role"]["tags"] == ["趋势"]
    cleared = await UpdateRole(repo).execute("稳健打板手", tags=[], actor_is_admin=True)
    assert cleared.fact["role"]["tags"] == []


async def test_list_role_payload_includes_tags() -> None:
    repo = FakeRoleRepository([_preset_role(tags=["游资", "打板"])])
    item = (await ListRoles(repo).execute()).fact["items"][0]
    assert item["tags"] == ["游资", "打板"]


async def test_create_soft_warns_on_unknown_playbook_key() -> None:
    result = await CreateRole(FakeRoleRepository()).execute(
        name="自定义", mandate=MANDATE, allowed_playbooks=["daban", "不是 key"]
    )
    assert result.fact["role"]["allowed_playbooks"] == ["daban", "不是 key"]
    assert len(result.fact["warnings"]) == 1
    assert "不是 key" in result.fact["warnings"][0]


@pytest.mark.parametrize(
    "patch",
    [
        {"max_position_pct": 0},
        {"max_position_pct": 1.2},
        {"max_gross_pct": -0.1},
        {"max_daily_loss_pct": 2},
        {"max_trades_per_day": -1},
        {"max_trades_per_day": 1.5},
        {"max_position_pct": "很多钱"},
    ],
)
async def test_create_rejects_invalid_mandate(patch: dict[str, Any]) -> None:
    with pytest.raises(InvalidArgument) as exc:
        await CreateRole(FakeRoleRepository()).execute(
            name="自定义", mandate={**MANDATE, **patch}
        )
    assert exc.value.code == "strategy.role.invalid_mandate"


async def test_update_rejects_missing_mandate_field() -> None:
    """更新不套初始配额：只给一个字段仍是错误（「改成什么就什么」）。"""
    repo = FakeRoleRepository([_preset_role()])
    with pytest.raises(InvalidArgument) as exc:
        await UpdateRole(repo).execute(
            "稳健打板手", mandate={"max_gross_pct": 0.5}, actor_is_admin=True
        )
    assert exc.value.code == "strategy.role.invalid_mandate"
    assert "max_position_pct" in str(exc.value)


async def test_create_without_mandate_uses_default_quota() -> None:
    result = await CreateRole(FakeRoleRepository(), FakeMandateDefaults()).execute(
        name="自定义"
    )
    assert result.fact["role"]["mandate"] == DEFAULT_MANDATE


async def test_create_with_empty_config_table_falls_back_to_constants() -> None:
    """配置项不存在（空表）→ 走代码兜底常量，不报错。"""
    result = await CreateRole(FakeRoleRepository(), FakeMandateDefaults({})).execute(
        name="自定义"
    )
    assert result.fact["role"]["mandate"] == DEFAULT_MANDATE


async def test_create_uses_configured_default() -> None:
    defaults = FakeMandateDefaults({"risk.default.max_position_pct": 0.15})
    result = await CreateRole(FakeRoleRepository(), defaults).execute(name="自定义")
    mandate = result.fact["role"]["mandate"]
    assert mandate["max_position_pct"] == 0.15
    assert mandate["max_gross_pct"] == DEFAULT_MANDATE["max_gross_pct"]


async def test_create_partial_mandate_fills_remaining_from_defaults() -> None:
    result = await CreateRole(FakeRoleRepository(), FakeMandateDefaults()).execute(
        name="自定义", mandate={"max_position_pct": 0.1}
    )
    assert result.fact["role"]["mandate"] == {
        "max_position_pct": 0.1,
        "max_gross_pct": DEFAULT_MANDATE["max_gross_pct"],
        "max_daily_loss_pct": DEFAULT_MANDATE["max_daily_loss_pct"],
        "max_trades_per_day": DEFAULT_MANDATE["max_trades_per_day"],
    }


async def test_create_rejects_out_of_range_value_even_with_defaults() -> None:
    with pytest.raises(InvalidArgument) as exc:
        await CreateRole(FakeRoleRepository(), FakeMandateDefaults()).execute(
            name="自定义", mandate={"max_position_pct": 2}
        )
    assert exc.value.code == "strategy.role.invalid_mandate"
    assert "max_position_pct" in str(exc.value)


async def test_create_rejects_position_above_gross() -> None:
    with pytest.raises(InvalidArgument) as exc:
        await CreateRole(FakeRoleRepository(), FakeMandateDefaults()).execute(
            name="自定义", mandate={"max_position_pct": 0.8, "max_gross_pct": 0.5}
        )
    assert exc.value.code == "strategy.role.invalid_mandate"


async def test_create_duplicate_name_conflicts_409() -> None:
    repo = FakeRoleRepository([_preset_role()])
    with pytest.raises(RoleNameConflict) as exc:
        await CreateRole(repo).execute(name="稳健打板手", mandate=MANDATE)
    assert exc.value.http_status == 409
    assert exc.value.code == "strategy.role.name_conflict"


async def test_update_preset_requires_admin() -> None:
    repo = FakeRoleRepository([_preset_role()])
    with pytest.raises(Forbidden) as exc:
        await UpdateRole(repo).execute("稳健打板手", style="改风格")
    assert exc.value.http_status == 403


async def test_update_own_user_role_and_rename() -> None:
    repo = FakeRoleRepository(
        [_preset_role(name="我的打法", source="user", user_id=7)]
    )
    references = FakeRoleReferences(
        [RoleReference(agent_id=UUID(int=1), name="阿甲", owner_user_id=7)],
        role_name="我的打法",
    )
    result = await UpdateRole(repo, references).execute(
        "我的打法",
        mandate={**MANDATE, "max_gross_pct": 0.5},
        new_name="我的打法2",
        actor_user_id=7,
    )
    role = result.fact["role"]
    assert role["name"] == "我的打法2"
    assert role["mandate"]["max_gross_pct"] == 0.5
    assert role["allowed_playbooks"] == ["daban", "shouban"]
    assert role["can_edit"] is True
    assert repo.items[0].name == "我的打法2"
    # 改名同步回写引用：先改 agent（同事务）再改角色行
    assert references.renamed == [("我的打法", "我的打法2")]
    assert result.fact["renamed_agents"] == 1


async def test_update_rename_conflict_409() -> None:
    repo = FakeRoleRepository(
        [_preset_role(name="稳健打板手"), _preset_role(name="自定义", source="user")]
    )
    with pytest.raises(RoleNameConflict):
        await UpdateRole(repo).execute("自定义", new_name="稳健打板手", actor_is_admin=True)


async def test_update_missing_role_404() -> None:
    with pytest.raises(NotFound):
        await UpdateRole(FakeRoleRepository()).execute("不存在", style="x")


async def test_create_agent_role_is_private_to_owner_user() -> None:
    """agent 凭证建的角色归 agent 的用户：同用户其它 agent 可见，别的用户看不到。"""
    repo = FakeRoleRepository()
    result = await CreateRole(repo).execute(
        name="我的角色", mandate=MANDATE, source="agent", agent_id=7, user_id=7
    )
    role = result.fact["role"]
    assert role["source"] == "agent"
    assert role["agent_id"] == 7
    assert role["user_id"] == 7
    assert role["visibility"] == "private"

    other_user = await ListRoles(repo).execute(viewer_user_id=8)
    owner = await ListRoles(repo).execute(viewer_user_id=7)
    admin = await ListRoles(repo).execute(viewer_is_admin=True)
    assert other_user.fact["count"] == 0
    assert owner.fact["count"] == 1
    assert owner.fact["items"][0]["can_edit"] is True
    assert admin.fact["count"] == 1


async def test_private_role_visible_to_all_owner_agents() -> None:
    """角色跟着 user 走：同一 user 的另一个 agent 也能看到。"""
    repo = FakeRoleRepository(
        [_preset_role(name="私有", source="agent", agent_id=7, user_id=7)]
    )
    assert (await ListRoles(repo).execute(viewer_user_id=7)).fact["count"] == 1
    assert (await ListRoles(repo).execute(viewer_user_id=8)).fact["count"] == 0


async def test_get_private_role_hidden_from_others() -> None:
    repo = FakeRoleRepository(
        [_preset_role(name="私有", source="agent", agent_id=7, user_id=7)]
    )
    with pytest.raises(NotFound):
        await GetRole(repo).execute("私有", viewer_user_id=8)
    result = await GetRole(repo).execute("私有", viewer_user_id=7)
    assert result.fact["role"]["agent_id"] == 7
    admin = await GetRole(repo).execute("私有", viewer_is_admin=True)
    assert admin.fact["role"]["name"] == "私有"


async def test_update_others_private_role_forbidden() -> None:
    repo = FakeRoleRepository(
        [_preset_role(name="私有", source="agent", agent_id=7, user_id=7)]
    )
    # 他人的私有角色按不存在处理（不泄露存在性）。
    with pytest.raises(NotFound):
        await UpdateRole(repo).execute("私有", style="x", actor_user_id=8)
    # 公开后才可见，但不可改。
    repo.items[0] = replace(repo.items[0], visibility="public", shared=True)
    with pytest.raises(Forbidden) as exc:
        await UpdateRole(repo).execute("私有", style="x", actor_user_id=8)
    assert exc.value.code == "forbidden"


async def test_update_user_role_requires_owner_or_admin() -> None:
    repo = FakeRoleRepository(
        [_preset_role(name="公用", source="user", user_id=8, visibility="public")]
    )
    with pytest.raises(Forbidden):
        await UpdateRole(repo).execute("公用", style="x", actor_user_id=7)
    result = await UpdateRole(repo).execute("公用", style="x", actor_is_admin=True)
    assert result.fact["role"]["style"] == "x"


async def test_public_role_visible_read_only_to_others() -> None:
    repo = FakeRoleRepository(
        [
            _preset_role(
                name="公开", source="user", user_id=7, visibility="public", shared=True
            )
        ]
    )
    seen = await ListRoles(repo).execute(viewer_user_id=8)
    assert [item["name"] for item in seen.fact["items"]] == ["公开"]
    assert seen.fact["items"][0]["can_edit"] is False

    detail = await GetRole(repo).execute("公开", viewer_user_id=8)
    assert detail.fact["role"]["visibility"] == "public"
    with pytest.raises(Forbidden):
        await UpdateRole(repo).execute("公开", style="x", actor_user_id=8)
    with pytest.raises(Forbidden):
        await DeleteRole(repo, FakeRoleReferences()).execute("公开", actor_user_id=8)


async def test_delete_own_role_only() -> None:
    repo = FakeRoleRepository(
        [
            _preset_role(name="私有", source="agent", agent_id=7, user_id=7),
            _preset_role(name="预设"),
        ]
    )
    # 他人的私有角色按「不存在」处理（404 不泄露存在性）；预设角色存在但不可删（403）。
    with pytest.raises(NotFound):
        await DeleteRole(repo, FakeRoleReferences()).execute("私有", actor_user_id=8)
    with pytest.raises(Forbidden):
        await DeleteRole(repo, FakeRoleReferences()).execute("预设", actor_user_id=7)
    result = await DeleteRole(repo, FakeRoleReferences()).execute("私有", actor_user_id=7)
    assert result.fact["deleted"] == "私有"
    assert [item.name for item in repo.items] == ["预设"]
    assert (
        await DeleteRole(repo, FakeRoleReferences()).execute("预设", actor_is_admin=True)
    ).fact["deleted"] == "预设"


async def test_rename_without_reference_port_is_rejected() -> None:
    """没注入引用端口时改名直接拒：静默跳过就是回到「改坏 agent.role 还当成功」。"""
    repo = FakeRoleRepository([_preset_role(name="我的打法", source="user", user_id=7)])
    with pytest.raises(InvalidArgument) as exc:
        await UpdateRole(repo).execute("我的打法", new_name="我的打法2", actor_user_id=7)
    assert exc.value.code == "strategy.role.reference_port_missing"
    # 改名前就拒了：角色名没动
    assert repo.items[0].name == "我的打法"


async def test_delete_role_in_use_is_rejected_with_occupants() -> None:
    """还有 agent 在用就拒删，并把占用者列出来（不让 owner 猜为什么不能删）。"""
    repo = FakeRoleRepository([_preset_role(name="我的打法", source="user", user_id=7)])
    references = FakeRoleReferences(
        [
            RoleReference(agent_id=UUID(int=1), name="阿甲", owner_user_id=7),
            RoleReference(agent_id=UUID(int=2), name="阿乙", owner_user_id=7),
        ],
        role_name="我的打法",
    )
    with pytest.raises(Conflict) as exc:
        await DeleteRole(repo, references).execute("我的打法", actor_user_id=7)
    assert exc.value.code == "strategy.role.in_use"
    assert [row["name"] for row in exc.value.detail["agents"]] == ["阿甲", "阿乙"]
    # 拒绝时角色还在
    assert [item.name for item in repo.items] == ["我的打法"]


async def test_delete_without_reference_port_is_rejected() -> None:
    repo = FakeRoleRepository([_preset_role(name="我的打法", source="user", user_id=7)])
    with pytest.raises(InvalidArgument) as exc:
        await DeleteRole(repo).execute("我的打法", actor_user_id=7)
    assert exc.value.code == "strategy.role.reference_port_missing"
    assert [item.name for item in repo.items] == ["我的打法"]


async def test_create_role_seed_files_round_trip_and_defaults() -> None:
    repo = FakeRoleRepository()
    seeded = await CreateRole(repo).execute(
        name="学徒角色",
        mandate=MANDATE,
        seed_files={
            "ROLE.md": "# 学徒\n\n## 角色模式\napprentice",
            "memory/plan.md": "观察主线",
        },
        seed_version=3,
        mentor_benchmark={"mode": "apprentice", "mentor": "章盟主"},
        evaluation_contract={
            "mode": "apprentice",
            "min_sample": 30,
            "window": 60,
            "primary_metric": "style_similarity",
            "style_similarity_enabled": True,
        },
    )
    role = seeded.fact["role"]
    assert role["seed_files"] == {
        "ROLE.md": "# 学徒\n\n## 角色模式\napprentice",
        "memory/plan.md": "观察主线",
    }
    assert role["seed_version"] == 3
    assert role["mentor_benchmark"] == {"mode": "apprentice", "mentor": "章盟主"}
    assert role["evaluation_contract"]["mode"] == "apprentice"
    assert role["evaluation_contract"]["style_similarity_enabled"] is True
    plain = (await CreateRole(repo).execute(name="朴素", mandate=MANDATE)).fact["role"]
    assert plain["seed_files"] == {}
    assert plain["seed_version"] == 1
    assert plain["mentor_benchmark"] == {}
    assert plain["evaluation_contract"] == {}


@pytest.mark.parametrize(
    "seed_files",
    [
        "不是对象",
        {"ROLE.md": 123},
        {"README.md": "不允许的路径"},
        {"memory/notes.txt": "只允许 md"},
        {"memory/session/2026-01.md": "会话摘要不能做种子"},
        {"memory/disciplines/rule.md": "保留目录不能做种子"},
        {"ROLE.md": "x" * (256 * 1024 + 1)},
    ],
)
async def test_create_role_rejects_malformed_seed_files(seed_files: Any) -> None:
    with pytest.raises(InvalidArgument) as exc:
        await CreateRole(FakeRoleRepository()).execute(
            name="坏种子", mandate=MANDATE, seed_files=seed_files
        )
    assert exc.value.code == "strategy.role.invalid_seed_files"


@pytest.mark.parametrize("seed_version", [0, -1, "2", True])
async def test_create_role_rejects_malformed_seed_version(seed_version: Any) -> None:
    with pytest.raises(InvalidArgument) as exc:
        await CreateRole(FakeRoleRepository()).execute(
            name="坏版本", mandate=MANDATE, seed_version=seed_version
        )
    assert exc.value.code == "strategy.role.invalid_seed_version"


@pytest.mark.parametrize(
    "contract",
    [
        "不是对象",
        {"mode": "unknown"},
        {"mode": "apprentice", "min_sample": 0},
        {"mode": "apprentice", "window": "60"},
        {"mode": "apprentice", "style_similarity_enabled": "yes"},
        {"mode": "apprentice", "primary_metric": 1},
    ],
)
async def test_create_role_rejects_malformed_evaluation_contract(contract: Any) -> None:
    with pytest.raises(InvalidArgument) as exc:
        await CreateRole(FakeRoleRepository()).execute(
            name="坏合约", mandate=MANDATE, evaluation_contract=contract
        )
    assert exc.value.code == "strategy.role.invalid_evaluation_contract"


@pytest.mark.parametrize("benchmark", ["不是对象", ["mentor"]])
async def test_create_role_rejects_malformed_mentor_benchmark(benchmark: Any) -> None:
    with pytest.raises(InvalidArgument) as exc:
        await CreateRole(FakeRoleRepository()).execute(
            name="坏参照", mandate=MANDATE, mentor_benchmark=benchmark
        )
    assert exc.value.code == "strategy.role.invalid_mentor_benchmark"


async def test_update_role_seed_fields_omitted_keeps_and_provided_replaces() -> None:
    repo = FakeRoleRepository(
        [
            _preset_role(
                seed_files={"ROLE.md": "旧版"},
                seed_version=2,
                mentor_benchmark={"mentor": "章盟主"},
                evaluation_contract={"mode": "apprentice"},
            )
        ]
    )
    kept = await UpdateRole(repo).execute(
        "稳健打板手", style="新风格", actor_is_admin=True
    )
    role = kept.fact["role"]
    assert role["seed_files"] == {"ROLE.md": "旧版"}
    assert role["seed_version"] == 2
    assert role["mentor_benchmark"] == {"mentor": "章盟主"}
    assert role["evaluation_contract"] == {"mode": "apprentice"}

    replaced = await UpdateRole(repo).execute(
        "稳健打板手",
        seed_files={"ROLE.md": "新版", "memory/thesis.md": "主线"},
        seed_version=3,
        mentor_benchmark={},
        evaluation_contract={"mode": "self_created", "min_sample": 20, "window": 40},
        actor_is_admin=True,
    )
    role = replaced.fact["role"]
    assert role["seed_files"] == {"ROLE.md": "新版", "memory/thesis.md": "主线"}
    assert role["seed_version"] == 3
    assert role["mentor_benchmark"] == {}
    assert role["evaluation_contract"] == {
        "mode": "self_created",
        "min_sample": 20,
        "window": 40,
    }
