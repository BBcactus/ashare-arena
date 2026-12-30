"""角色卡（ROLE.md）解析、评估状态判定与读取服务单测（不连库）。"""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID

from app.strategy.application.role_cards import GetAgentRoleCard
from app.strategy.domain.role_cards import (
    evaluation_status,
    is_declared_text,
    merge_role_card,
    parse_role_card,
    render_role_card,
    role_evaluation_status,
)
from tests.test_strategy_roles import FakeRoleRepository, _preset_role

AGENT_ID = UUID("00000000-0000-0000-0000-000000000001")

CARD_MD = """# 角色卡

- 模式：self_created
- 声明风格：左侧低吸
- 关注域：情绪冰点与连板修复
- 验证方式：20 日滚动风险调整收益
- 当前主要假设：冰点后首板溢价回升
"""


class FakeFiles:
    def __init__(self, files: dict[str, str] | None = None) -> None:
        self.files = dict(files or {})

    async def get_memory_file(self, agent_id: UUID, path: str) -> object | None:
        if agent_id != AGENT_ID:
            return None
        content = self.files.get(path)
        if content is None:
            return None
        return SimpleNamespace(content=content, path=path)


def test_parse_render_and_merge_round_trip() -> None:
    card = parse_role_card(CARD_MD)
    assert card == {
        "mode": "self_created",
        "declared_style": "左侧低吸",
        "focus": "情绪冰点与连板修复",
        "verification": "20 日滚动风险调整收益",
        "main_hypothesis": "冰点后首板溢价回升",
    }
    rendered = render_role_card(card)
    assert parse_role_card(rendered) == card

    updated = merge_role_card(
        CARD_MD,
        {"declared_style": "右侧趋势", "main_hypothesis": None, "focus": ""},
    )
    assert updated["declared_style"] == "右侧趋势"
    assert updated["main_hypothesis"] == "冰点后首板溢价回升"
    assert updated["focus"] == "情绪冰点与连板修复"

    # 中文标签同样可更新
    merged_cn = render_role_card(merge_role_card(CARD_MD, {"关注域": "政策与新闻"}))
    assert parse_role_card(merged_cn)["focus"] == "政策与新闻"


def test_placeholder_style_is_not_declared() -> None:
    assert is_declared_text("左侧低吸") is True
    assert is_declared_text("") is False
    assert is_declared_text("（待填写）") is False
    assert is_declared_text("（待填写：我是什么风格，例如专注某类周期/题材/打法）") is False
    assert evaluation_status({}, "左侧低吸") == "incubating"
    assert evaluation_status({"mode": "self_created"}, "左侧低吸") == "incubating"
    assert (
        evaluation_status(
            {"mode": "self_created", "primary_metric": "risk_adjusted_return"},
            "（待填写）",
        )
        == "incubating"
    )
    assert (
        evaluation_status(
            {"mode": "self_created", "primary_metric": "risk_adjusted_return"},
            "左侧低吸",
        )
        == "evaluable"
    )
    # 显式关闭风格相似度仍按自洽度评估
    assert (
        evaluation_status(
            {
                "mode": "self_created",
                "primary_metric": "self_consistency",
                "style_similarity_enabled": False,
            },
            "左侧低吸",
        )
        == "evaluable"
    )


def test_role_evaluation_status_reads_role_md_then_style() -> None:
    contract = {"mode": "self_created", "primary_metric": "risk_adjusted_return"}
    assert role_evaluation_status(contract, {"ROLE.md": CARD_MD}, None) == "evaluable"
    assert (
        role_evaluation_status(
            contract,
            {"ROLE.md": "已改写为自由笔记，没有角色卡字段"},
            "右侧趋势",
        )
        == "evaluable"
    )
    assert role_evaluation_status(contract, {}, "") == "incubating"


async def test_get_role_card_prefers_workspace_file() -> None:
    role = _preset_role(
        name="自创角色",
        seed_files={"ROLE.md": "seed 内容（不应优先）"},
        evaluation_contract={"mode": "self_created", "primary_metric": "risk_adjusted_return"},
        template_key="self_created",
        source="user",
    )
    fact = await GetAgentRoleCard(
        FakeFiles({"ROLE.md": CARD_MD}), FakeRoleRepository([role])
    ).execute(agent_id=AGENT_ID, role_name="自创角色")
    assert fact["source"] == "workspace"
    assert fact["path"] == "ROLE.md"
    assert fact["content"] == CARD_MD
    assert fact["mode"] == "self_created"
    assert fact["declared_style"] == "左侧低吸"
    assert fact["evaluation_status"] == "evaluable"
    assert fact["template_key"] == "self_created"
    assert fact["evaluation_contract"]["primary_metric"] == "risk_adjusted_return"


async def test_get_role_card_falls_back_to_role_seed() -> None:
    role = _preset_role(
        name="学徒角色",
        seed_files={"ROLE.md": CARD_MD},
        evaluation_contract={"mode": "apprentice", "primary_metric": "mentor_similarity"},
        mentor_benchmark={"mentor": "章盟主"},
        template_key="apprentice",
    )
    fact = await GetAgentRoleCard(FakeFiles(), FakeRoleRepository([role])).execute(
        agent_id=AGENT_ID, role_name="学徒角色"
    )
    assert fact["source"] == "role_seed"
    assert fact["content"] == CARD_MD
    assert fact["evaluation_status"] == "evaluable"
    assert fact["seed_version"] == 1
    assert "memory/playbook.md" not in fact["seed_files"]
    assert "ROLE.md" in fact["seed_files"]


async def test_get_role_card_incubating_when_nothing_declared() -> None:
    role = _preset_role(
        name="空白角色",
        seed_files={},
        style="",
        evaluation_contract={},
    )
    fact = await GetAgentRoleCard(FakeFiles(), FakeRoleRepository([role])).execute(
        agent_id=AGENT_ID, role_name="空白角色"
    )
    assert fact["source"] == "none"
    assert fact["content"] == ""
    assert fact["evaluation_status"] == "incubating"
    assert not fact["declared_style"]
    assert fact["mode"] is None


async def test_get_role_card_without_role_and_with_style_fallback() -> None:
    fact = await GetAgentRoleCard(FakeFiles({"ROLE.md": CARD_MD}), FakeRoleRepository([])).execute(
        agent_id=AGENT_ID, role_name="已删除角色"
    )
    assert fact["source"] == "workspace"
    assert fact["evaluation_status"] == "incubating"  # 无评估契约
    assert fact["evaluation_contract"] == {}


async def test_get_role_card_other_agent_has_no_workspace_file() -> None:
    role = _preset_role(name="角色", seed_files={"ROLE.md": CARD_MD})
    fact = await GetAgentRoleCard(
        FakeFiles({"ROLE.md": CARD_MD}), FakeRoleRepository([role])
    ).execute(agent_id=UUID("00000000-0000-0000-0000-000000000002"), role_name="角色")
    assert fact["source"] == "role_seed"


def test_role_payload_exposes_evaluation_status_and_template_key() -> None:
    from app.strategy.application.roles import role_payload

    role = _preset_role(
        name="自创",
        source="user",
        user_id=7,
        template_key="self_created",
        evaluation_contract={"mode": "self_created", "primary_metric": "risk_adjusted_return"},
        seed_files={"ROLE.md": CARD_MD},
    )
    payload = role_payload(role, viewer_user_id=7, viewer_is_admin=False)
    assert payload["template_key"] == "self_created"
    assert payload["evaluation_status"] == "evaluable"
    empty = replace(role, evaluation_contract={}, seed_files={}, style="")
    assert role_payload(empty, viewer_user_id=7, viewer_is_admin=False)["evaluation_status"] == "incubating"
