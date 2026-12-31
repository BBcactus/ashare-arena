"""角色启动包模板（apprentice / self_created / hybrid）与模板实例化单测（不连库）。"""
from __future__ import annotations

from uuid import UUID

import pytest

from app.shared.kernel.errors import NotFound
from app.strategy.application.role_templates import (
    InstantiateRoleTemplate,
    list_template_payloads,
    template_payload,
)
from app.strategy.domain.errors import RoleNameConflict
from app.strategy.domain.role_cards import parse_role_card
from app.strategy.domain.role_templates import (
    TEMPLATE_KEYS,
    get_role_template,
    list_role_templates,
)
from tests.test_strategy_roles import FakeRoleRepository

AGENT_ID = UUID("00000000-0000-0000-0000-000000000042")
USER_ID = UUID("00000000-0000-0000-0000-000000000007")


def test_list_templates_covers_three_modes_and_card_fields() -> None:
    items = list_template_payloads()
    assert [item["key"] for item in items] == [
        "apprentice",
        "self_created",
        "hybrid",
    ]
    assert [item["mode"] for item in items] == list(TEMPLATE_KEYS)
    assert [t.key for t in list_role_templates()] == list(TEMPLATE_KEYS)

    for item in items:
        assert {"ROLE.md", "SOUL.md", "AGENTS.md"} <= set(item["seed_files"])
        assert item["seed_version"] == 1
        card = parse_role_card(item["seed_files"]["ROLE.md"])
        assert card["mode"] == item["mode"]
        assert card["declared_style"]
        assert card["focus"] and card["verification"] and card["main_hypothesis"]
        contract = item["evaluation_contract"]
        assert contract["mode"] == item["mode"]
        assert contract["min_sample"] >= 1 and contract["window"] >= 1
        assert contract["primary_metric"]
        # 启动素材不含平台强制指令
        for text in item["seed_files"].values():
            assert "必须" not in text

    apprentice, self_created, hybrid = items
    assert apprentice["evaluation_contract"]["style_similarity_enabled"] is True
    assert self_created["evaluation_contract"]["style_similarity_enabled"] is False
    assert hybrid["evaluation_contract"]["style_similarity_enabled"] is False
    assert self_created["mentor_benchmark"] == {}
    assert "龙虎榜" in apprentice["mentor_benchmark"]["notes"]
    assert "mentors" in hybrid["mentor_benchmark"]
    assert "memory/playbook.md" in self_created["seed_files"]


def test_unknown_template_raises_not_found() -> None:
    with pytest.raises(NotFound) as exc:
        get_role_template("ghost")
    assert exc.value.code == "strategy.role_template.not_found"
    with pytest.raises(NotFound):
        template_payload("ghost")
    assert get_role_template("self_created").key == "self_created"


async def test_instantiate_self_created_undeclared_style_stays_incubating() -> None:
    repo = FakeRoleRepository()
    result = await InstantiateRoleTemplate(repo).execute(
        "self_created", name="自创甲", actor_user_id=USER_ID
    )
    role = result.fact["role"]
    assert role["name"] == "自创甲"
    assert role["template_key"] == "self_created"
    assert role["source"] == "user"
    assert role["evaluation_status"] == "incubating"
    assert role["evaluation_contract"]["mode"] == "self_created"
    assert role["evaluation_contract"]["style_similarity_enabled"] is False
    assert sorted(role["seed_files"]) == [
        "AGENTS.md",
        "ROLE.md",
        "SOUL.md",
        "memory/playbook.md",
    ]
    assert repo.items[0].template_key == "self_created"


async def test_instantiate_with_declared_style_becomes_evaluable() -> None:
    repo = FakeRoleRepository()
    result = await InstantiateRoleTemplate(repo).execute(
        "self_created",
        name="自创乙",
        role_card={
            "declared_style": "左侧低吸",
            "main_hypothesis": "情绪冰点后修复",
            "mode": "self_created",
        },
        actor_user_id=USER_ID,
    )
    role = result.fact["role"]
    assert role["evaluation_status"] == "evaluable"
    card = parse_role_card(role["seed_files"]["ROLE.md"])
    assert card["declared_style"] == "左侧低吸"
    assert card["main_hypothesis"] == "情绪冰点后修复"
    assert card["mode"] == "self_created"


async def test_instantiate_apprentice_defaults_and_mentor_benchmark() -> None:
    result = await InstantiateRoleTemplate(FakeRoleRepository()).execute(
        "apprentice", actor_user_id=USER_ID
    )
    role = result.fact["role"]
    assert role["name"] == "学徒模板"
    assert role["template_key"] == "apprentice"
    assert role["mentor_benchmark"]["style_dimensions"]
    assert role["mentor_benchmark"]["confidence"] == "pending"
    # 占位风格未声明 → 孵化
    assert role["evaluation_status"] == "incubating"
    assert "memory/playbook.md" in role["seed_files"]


async def test_instantiate_hybrid_card_mode_syncs_contract() -> None:
    result = await InstantiateRoleTemplate(FakeRoleRepository()).execute(
        "hybrid",
        name="混合丙",
        role_card={"mode": "hybrid（混合）", "declared_style": "多导师融合"},
        actor_user_id=USER_ID,
    )
    role = result.fact["role"]
    assert role["template_key"] == "hybrid"
    assert role["evaluation_contract"]["mode"] == "hybrid"
    assert role["evaluation_contract"]["style_similarity_enabled"] is False
    assert role["evaluation_status"] == "evaluable"


async def test_instantiate_agent_actor_source_is_agent() -> None:
    repo = FakeRoleRepository()
    result = await InstantiateRoleTemplate(repo).execute(
        "self_created",
        name="agent 自创",
        actor_user_id=USER_ID,
        actor_agent_id=AGENT_ID,
    )
    role = result.fact["role"]
    assert role["source"] == "agent"
    assert role["agent_id"] == AGENT_ID


async def test_instantiate_duplicate_name_conflicts() -> None:
    repo = FakeRoleRepository()
    await InstantiateRoleTemplate(repo).execute(
        "self_created", name="重复名", actor_user_id=USER_ID
    )
    with pytest.raises(RoleNameConflict):
        await InstantiateRoleTemplate(repo).execute(
            "self_created", name="重复名", actor_user_id=USER_ID
        )


async def test_instantiate_unknown_template_not_found() -> None:
    with pytest.raises(NotFound):
        await InstantiateRoleTemplate(FakeRoleRepository()).execute(
            "ghost", name="幽灵", actor_user_id=USER_ID
        )
