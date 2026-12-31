"""旧角色 seed_files 补全脚本单测：纯函数、dry-run/apply 与不覆盖（不连库）。"""
from __future__ import annotations

from uuid import UUID

from app.strategy.domain.role_cards import parse_role_card
from scripts.migrate_role_seeds import (
    apply_role_plan,
    build_role_plan,
    generate_seed_files,
    merge_evaluation_contract,
    merge_seed_files,
    resolve_role_mode,
    run_migration,
    seed_agents_for_role,
)
from tests.test_role_seed import FakeMemoryRepo
from tests.test_strategy_roles import FakeRoleRepository, _preset_role

AGENT_ID = UUID("00000000-0000-0000-0000-0000000000a1")
OTHER_AGENT_ID = UUID("00000000-0000-0000-0000-0000000000b2")

BRIEF = {
    "persona": "只在主线题材里做最强换手板。",
    "buy_logic": "首板放量换手充分、主线共振时打板。",
    "sell_logic": "次日竞价不及预期直接走，封板则持有。",
    "risk_discipline": "单票不超过两成，连续两笔亏损降仓。",
    "notes": "复盘重点看情绪周期和龙头反馈。",
}


def test_generate_seed_files_from_full_brief() -> None:
    role = {
        "name": "稳健打板手",
        "source": "preset",
        "style": "主线打板",
        "horizon": "1d",
        "tags": ["打板", "主线"],
        "brief": BRIEF,
        "seed_files": {},
        "evaluation_contract": {},
    }
    files = generate_seed_files(role)
    assert set(files) == {"ROLE.md", "SOUL.md", "AGENTS.md", "memory/playbook.md"}
    card = parse_role_card(files["ROLE.md"])
    assert card["mode"] == "apprentice"
    assert card["declared_style"] == "主线打板"
    assert card["main_hypothesis"] == BRIEF["notes"]
    assert "1d" in card["focus"] and "打板" in card["focus"]
    assert "只在主线题材里做最强换手板。" in files["SOUL.md"]
    assert BRIEF["buy_logic"] in files["AGENTS.md"]
    assert BRIEF["sell_logic"] in files["memory/playbook.md"]
    assert BRIEF["risk_discipline"] in files["memory/playbook.md"]
    # 启动素材不写平台强制指令
    for text in files.values():
        assert "必须" not in text


def test_generate_seed_files_without_logic_has_no_playbook() -> None:
    role = {
        "name": "自由研究员",
        "source": "user",
        "style": "",
        "horizon": "",
        "tags": [],
        "brief": {"persona": "慢慢形成自己的想法。"},
        "seed_files": {},
        "evaluation_contract": {},
    }
    files = generate_seed_files(role)
    assert set(files) == {"ROLE.md", "SOUL.md", "AGENTS.md"}
    assert "memory/playbook.md" not in files
    assert "暂无初始打法草稿" in files["AGENTS.md"]
    card = parse_role_card(files["ROLE.md"])
    assert card["mode"] == "self_created"
    assert card["declared_style"] == "（待填写）"


def test_resolve_role_mode_precedence() -> None:
    assert resolve_role_mode({"evaluation_contract": {"mode": "hybrid"}}) == "hybrid"
    assert (
        resolve_role_mode(
            {"evaluation_contract": {"mode": "hybrid"}, "source": "preset"}
        )
        == "hybrid"
    )
    assert resolve_role_mode({"source": "preset"}) == "apprentice"
    assert resolve_role_mode({"mentor_benchmark": {"mentor": "章盟主"}}) == "apprentice"
    assert resolve_role_mode({"source": "user", "evaluation_contract": {}}) == "self_created"
    assert (
        resolve_role_mode({"evaluation_contract": {"mode": "invalid"}}) == "self_created"
    )


def test_merge_evaluation_contract_fills_only_missing() -> None:
    merged, added = merge_evaluation_contract(
        {"mode": "self_created", "min_sample": 50, "primary_metric": ""},
        "apprentice",
    )
    assert merged["mode"] == "self_created"
    assert merged["min_sample"] == 50
    assert merged["window"] == 20
    assert merged["primary_metric"] == "risk_adjusted_return"
    assert merged["style_similarity_enabled"] is False
    assert sorted(added) == ["primary_metric", "style_similarity_enabled", "window"]

    empty, added_empty = merge_evaluation_contract(None, "apprentice")
    assert empty["mode"] == "apprentice"
    assert empty["style_similarity_enabled"] is True
    assert "mode" in added_empty and "min_sample" in added_empty


def test_merge_seed_files_never_overwrites_non_empty_existing() -> None:
    existing = {"ROLE.md": "agent 原创角色卡", "SOUL.md": "   ", "custom.md": "保留"}
    generated = {
        "ROLE.md": "生成的角色卡",
        "SOUL.md": "生成的 SOUL",
        "AGENTS.md": "生成的 AGENTS",
    }
    merged, added = merge_seed_files(existing, generated)
    assert merged["ROLE.md"] == "agent 原创角色卡"
    assert merged["custom.md"] == "保留"
    assert merged["SOUL.md"] == "生成的 SOUL"
    assert merged["AGENTS.md"] == "生成的 AGENTS"
    assert sorted(added) == ["AGENTS.md", "SOUL.md"]


def test_build_role_plan_and_apply() -> None:
    role = _preset_role(
        name="稳健打板手",
        brief=BRIEF,
        style="主线打板",
        seed_files={},
        evaluation_contract={},
    )
    plan = build_role_plan(
        {
            "name": role.name,
            "status": role.status,
            "source": role.source,
            "style": role.style,
            "horizon": role.horizon,
            "tags": list(role.tags),
            "brief": dict(role.brief),
            "seed_files": dict(role.seed_files),
            "mentor_benchmark": dict(role.mentor_benchmark),
            "evaluation_contract": dict(role.evaluation_contract),
        }
    )
    assert plan["name"] == "稳健打板手"
    assert plan["changed"] is True
    assert plan["mode"] == "apprentice"
    assert set(plan["added_files"]) == {
        "ROLE.md",
        "SOUL.md",
        "AGENTS.md",
        "memory/playbook.md",
    }
    assert plan["evaluation_contract"]["mode"] == "apprentice"


async def test_apply_role_plan_skips_unchanged_and_writes_changed() -> None:
    role = _preset_role(
        name="稳健打板手",
        brief=BRIEF,
        style="主线打板",
        seed_files={},
        evaluation_contract={},
    )
    repo = FakeRoleRepository([role])
    payload = {
        "name": role.name,
        "status": role.status,
        "source": role.source,
        "style": role.style,
        "horizon": role.horizon,
        "tags": list(role.tags),
        "brief": dict(role.brief),
        "seed_files": dict(role.seed_files),
        "mentor_benchmark": dict(role.mentor_benchmark),
        "evaluation_contract": dict(role.evaluation_contract),
    }
    dry_plan = build_role_plan(payload)
    assert await apply_role_plan(repo, dry_plan) is True
    stored = await repo.get("稳健打板手")
    assert stored is not None
    assert "ROLE.md" in stored.seed_files
    assert stored.evaluation_contract["mode"] == "apprentice"

    # 基于已写回的角色再算 plan：不再变化
    updated_payload = dict(payload)
    updated_payload["seed_files"] = dict(stored.seed_files)
    updated_payload["evaluation_contract"] = dict(stored.evaluation_contract)
    second = build_role_plan(updated_payload)
    assert second["changed"] is False
    assert await apply_role_plan(repo, second) is False


async def test_run_migration_dry_run_does_not_write() -> None:
    role = _preset_role(
        name="稳健打板手",
        brief=BRIEF,
        style="主线打板",
        seed_files={},
        evaluation_contract={},
    )
    repo = FakeRoleRepository([role])
    summary = await run_migration(
        apply=False,
        role_repo=repo,
        agent_repo=FakeMemoryRepo(),
        agent_ids_by_role={"稳健打板手": [AGENT_ID]},
    )
    assert summary["mode"] == "dry-run"
    assert summary["roles_scanned"] == 1
    assert summary["roles_changed"] == 1
    assert summary["roles"][0]["changed"] is True
    assert summary["roles"][0]["bound_agents"] == [str(AGENT_ID)]
    assert summary["agents_seeded"] == []
    stored = await repo.get("稳健打板手")
    assert stored is not None
    assert stored.seed_files == {}
    assert stored.evaluation_contract == {}


async def test_run_migration_apply_seeds_missing_only_and_is_idempotent() -> None:
    role = _preset_role(
        name="稳健打板手",
        brief=BRIEF,
        style="主线打板",
        seed_files={},
        evaluation_contract={},
    )
    repo = FakeRoleRepository([role])
    agent_files = FakeMemoryRepo(
        {"ROLE.md": ("agent 自己写的角色卡", 5), "MEMORY.md": ("我的笔记", 2)}
    )
    summary = await run_migration(
        apply=True,
        role_repo=repo,
        agent_repo=agent_files,
        agent_ids_by_role={"稳健打板手": [AGENT_ID]},
    )
    assert summary["mode"] == "apply"
    assert summary["roles_changed"] == 1
    stored = await repo.get("稳健打板手")
    assert stored is not None
    assert stored.seed_files["ROLE.md"].startswith("# 角色卡")
    assert summary["agent_errors"] == []
    seeded = summary["agents_seeded"][0]
    assert seeded["agent_id"] == str(AGENT_ID)
    assert sorted(seeded["created"]) == ["AGENTS.md", "SOUL.md", "memory/playbook.md"]
    assert seeded["skipped_existing"] == ["ROLE.md"]
    # agent 已有文件不被覆盖
    assert agent_files.files["ROLE.md"] == ("agent 自己写的角色卡", 5)
    assert agent_files.files["MEMORY.md"] == ("我的笔记", 2)
    assert "AGENTS.md" in agent_files.files

    # 第二次 apply：角色不再变化，agent 文件也不变
    second = await run_migration(
        apply=True,
        role_repo=repo,
        agent_repo=agent_files,
        agent_ids_by_role={"稳健打板手": [AGENT_ID]},
    )
    assert second["roles_changed"] == 0
    assert second["agents_seeded"][0]["created"] == []
    assert agent_files.files["ROLE.md"] == ("agent 自己写的角色卡", 5)


async def test_run_migration_skips_non_active_unless_all_statuses() -> None:
    draft = _preset_role(
        name="草稿角色", status="draft", brief=BRIEF, seed_files={}, evaluation_contract={}
    )
    repo = FakeRoleRepository([draft])
    summary = await run_migration(
        apply=False, role_repo=repo, agent_repo=FakeMemoryRepo(), agent_ids_by_role={}
    )
    assert summary["roles_planned"] == 0
    assert summary["roles_skipped"] == [{"name": "草稿角色", "reason": "status!=active"}]

    summary_all = await run_migration(
        apply=False,
        all_statuses=True,
        role_repo=repo,
        agent_repo=FakeMemoryRepo(),
        agent_ids_by_role={},
    )
    assert summary_all["roles_planned"] == 1
    assert summary_all["roles_skipped"] == []


async def test_seed_agents_for_role_records_errors_and_continues() -> None:
    class ExplodingRepo(FakeMemoryRepo):
        async def write_memory_file(self, *, agent_id: UUID, **kwargs: object) -> object:
            if agent_id == OTHER_AGENT_ID:
                raise RuntimeError("db down")
            return await super().write_memory_file(agent_id=agent_id, **kwargs)

    repo = ExplodingRepo()
    result = await seed_agents_for_role(
        repo, [AGENT_ID, OTHER_AGENT_ID], {"ROLE.md": "# 角色卡\n"}
    )
    assert [item["agent_id"] for item in result["seeded"]] == [str(AGENT_ID)]
    assert result["errors"] == [
        {"agent_id": str(OTHER_AGENT_ID), "error": "db down"}
    ]
