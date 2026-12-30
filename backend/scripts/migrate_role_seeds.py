"""旧角色 seed_files 补全脚本（自主成长 Phase 2）。

把既有 role（尤其 ``status=active`` 的内置/自定义角色）的 ``brief`` 五段转成工作区
启动种子（``SOUL.md`` / ``ROLE.md`` / ``AGENTS.md``，有 ``buy_logic``/``sell_logic``
时再加 ``memory/playbook.md``），并给已绑定这些角色的 agent 补缺失工作区文件。

**只补缺失、不覆盖**：
- 已有非空 ``seed_files[path]`` 一律保留；``evaluation_contract`` 只补缺失键；
- 对已绑定 agent 复用 ``seed_workspace_from_role``：只写不存在的工作区文件，
  agent 已改过的 ``ROLE.md`` / ``SOUL.md`` / ``AGENTS.md`` / playbook 绝不覆盖。

默认 dry-run（只打印计划，不写库）；加 ``--apply`` 才落库。

用法（在 backend/ 下）：

    python scripts/migrate_role_seeds.py            # dry-run
    python scripts/migrate_role_seeds.py --apply    # 写入
    python scripts/migrate_role_seeds.py --all-statuses --apply
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.strategy.domain.models import EVALUATION_MODES
from app.strategy.domain.role_cards import render_role_card

_DEFAULT_CONTRACT: dict[str, Any] = {
    "min_sample": 20,
    "window": 20,
    "primary_metric": "risk_adjusted_return",
}


def _clean_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _brief_sections(role: Mapping[str, Any]) -> dict[str, str]:
    brief = role.get("brief")
    if not isinstance(brief, Mapping):
        return {}
    sections: dict[str, str] = {}
    for key, value in brief.items():
        text = _clean_text(value)
        if text:
            sections[str(key)] = text
    return sections


def resolve_role_mode(role: Mapping[str, Any]) -> str:
    """合法 evaluation_contract.mode 优先；否则按来源/导师基准给出保守默认。"""
    contract = role.get("evaluation_contract")
    if isinstance(contract, Mapping):
        mode = contract.get("mode")
        if isinstance(mode, str) and mode.strip() in EVALUATION_MODES:
            return mode.strip()
    benchmark = role.get("mentor_benchmark")
    if isinstance(benchmark, Mapping) and benchmark:
        return "apprentice"
    if role.get("source") == "preset":
        return "apprentice"
    return "self_created"


def merge_evaluation_contract(
    existing: Any, mode: str
) -> tuple[dict[str, Any], list[str]]:
    """补齐缺失的评估契约字段（保留已有值），返回 ``(merged, added_keys)``。"""
    merged: dict[str, Any] = (
        dict(existing) if isinstance(existing, Mapping) else {}
    )
    current_mode = merged.get("mode")
    resolved_mode = (
        current_mode.strip()
        if isinstance(current_mode, str) and current_mode.strip()
        else mode
    )
    defaults: dict[str, Any] = {
        "mode": mode,
        **_DEFAULT_CONTRACT,
        "style_similarity_enabled": resolved_mode == "apprentice",
    }
    added: list[str] = []
    for key, value in defaults.items():
        current = merged.get(key)
        if current is None or (isinstance(current, str) and not current.strip()):
            merged[key] = value
            added.append(key)
    return merged, added


def generate_seed_files(role: Mapping[str, Any]) -> dict[str, str]:
    """从角色 brief 五段/风格生成启动工作区文件（纯函数）。"""
    name = _clean_text(role.get("name")) or "未命名角色"
    sections = _brief_sections(role)
    persona = sections.get("persona", "")
    buy = sections.get("buy_logic", "")
    sell = sections.get("sell_logic", "")
    risk = sections.get("risk_discipline", "")
    notes = sections.get("notes", "")
    style = _clean_text(role.get("style"))
    horizon = _clean_text(role.get("horizon"))
    tags = [str(tag) for tag in (role.get("tags") or []) if str(tag).strip()]
    mode = resolve_role_mode(role)

    soul_parts = [f"# SOUL\n\n## 我是谁\n{persona or f'（{name}：待填写角色定位）'}"]
    profile_lines: list[str] = []
    if style:
        profile_lines.append(f"- 风格：{style}")
    if horizon:
        profile_lines.append(f"- 周期：{horizon}")
    if tags:
        profile_lines.append(f"- 标签：{' / '.join(tags)}")
    if profile_lines:
        soul_parts.append("## 风格与周期\n" + "\n".join(profile_lines))
    soul_parts.append(
        "## 长期关注\n"
        + (notes or "- 周期、资金、政策与情绪的变化；保留对反例的开放态度。")
    )
    soul_parts.append("（由既有角色 brief 生成的初始启动素材，可按自己的理解改写。）")
    soul = "\n\n".join(soul_parts) + "\n"

    focus = " / ".join(part for part in (horizon, *tags) if part) or "（待填写）"
    card = render_role_card(
        {
            "mode": mode,
            "declared_style": style or "（待填写）",
            "focus": focus,
            "verification": "按评估契约（"
            f"{mode}）跟踪交易样本、回撤与复盘记录，逐步验证假设。",
            "main_hypothesis": notes or persona or "（待填写）",
        }
    )

    agents_parts = [
        (
            "# AGENTS\n\n"
            "这是你的工作区启动说明，供你记录自己的工作方式，不是平台下发的任务清单。"
        ),
        "## 角色参考（来自既有角色 brief）\n"
        + "\n".join(
            line
            for line in (
                f"- 角色：{name}",
                f"- 买入逻辑：{buy}" if buy else "",
                f"- 卖出逻辑：{sell}" if sell else "",
                f"- 风险纪律：{risk}" if risk else "",
                f"- 备注：{notes}" if notes else "",
            )
            if line
        ),
        (
            "## 启动建议\n"
            "- 按自己的判断研究、观察或交易；平台事件只是中性信息，不要求逐条响应。\n"
            "- 重要判断与复盘可以写进 memory/ 下的笔记，方便日后对照。"
        ),
    ]
    if not (buy or sell):
        agents_parts.append(
            "> 本角色 brief 未提供买卖逻辑，暂无初始打法草稿（memory/playbook.md）。"
        )
    agents = "\n\n".join(agents_parts) + "\n"

    files: dict[str, str] = {
        "ROLE.md": card,
        "SOUL.md": soul,
        "AGENTS.md": agents,
    }
    if buy or sell:
        playbook_parts = ["# 初始打法草稿\n\n> 由既有角色 brief 生成的初始 playbook seed，可按自己的观察逐步改写。"]
        playbook_parts.append("## 买入逻辑\n" + (buy or "（待填写）"))
        playbook_parts.append("## 卖出逻辑\n" + (sell or "（待填写）"))
        playbook_parts.append("## 风险纪律\n" + (risk or "（待填写）"))
        if notes:
            playbook_parts.append("## 说明\n" + notes)
        files["memory/playbook.md"] = "\n\n".join(playbook_parts) + "\n"
    return files


def merge_seed_files(
    existing: Any, generated: Mapping[str, str]
) -> tuple[dict[str, str], list[str]]:
    """只补缺失/空串的 seed_files，保留已有非空内容；返回 ``(merged, added_paths)``。"""
    merged: dict[str, str] = {}
    if isinstance(existing, Mapping):
        for path, content in existing.items():
            if isinstance(path, str):
                merged[path] = content if isinstance(content, str) else str(content)
    added: list[str] = []
    for path, content in generated.items():
        current = merged.get(path)
        if isinstance(current, str) and current.strip():
            continue
        merged[path] = content
        added.append(path)
    return merged, added


def build_role_plan(role: Mapping[str, Any]) -> dict[str, Any]:
    """为一条角色生成迁移计划（纯函数，不写库）。"""
    mode = resolve_role_mode(role)
    generated = generate_seed_files(role)
    seed_files, added_files = merge_seed_files(role.get("seed_files"), generated)
    contract, added_contract_keys = merge_evaluation_contract(
        role.get("evaluation_contract"), mode
    )
    return {
        "name": _clean_text(role.get("name")),
        "status": _clean_text(role.get("status")) or "active",
        "source": _clean_text(role.get("source")) or "user",
        "mode": mode,
        "generated_files": sorted(generated),
        "added_files": added_files,
        "seed_files": seed_files,
        "evaluation_contract": contract,
        "added_contract_keys": added_contract_keys,
        "changed": bool(added_files or added_contract_keys),
    }


async def apply_role_plan(role_repo: Any, plan: Mapping[str, Any]) -> bool:
    """把一条计划写入 role（只更新 seed_files / evaluation_contract）。"""
    if not plan.get("changed"):
        return False
    await role_repo.update(
        str(plan["name"]),
        seed_files=plan["seed_files"],
        evaluation_contract=plan["evaluation_contract"],
    )
    return True


async def seed_agents_for_role(
    agent_repo: Any, agent_ids: list[Any], seed_files: Mapping[str, str]
) -> dict[str, Any]:
    """对已绑定该角色的 agent 逐个调用 seed_workspace_from_role（只补缺失文件）。"""
    from app.agent.application.role_seed import seed_workspace_from_role

    seeded: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for agent_id in agent_ids:
        try:
            result = await seed_workspace_from_role(
                agent_repo, agent_id=agent_id, seed_files=seed_files
            )
            seeded.append(
                {
                    "agent_id": str(agent_id),
                    "created": list(result.created),
                    "skipped_existing": list(result.skipped_existing),
                    "rejected": dict(result.rejected),
                }
            )
        except Exception as exc:  # noqa: BLE001 - 汇总后继续处理其它 agent
            errors.append({"agent_id": str(agent_id), "error": str(exc)})
    return {"seeded": seeded, "errors": errors}


def _row_payload(row: Any) -> dict[str, Any]:
    return {
        "name": getattr(row, "name", None),
        "status": getattr(row, "status", None),
        "source": getattr(row, "source", None),
        "style": getattr(row, "style", None),
        "horizon": getattr(row, "horizon", None),
        "tags": list(getattr(row, "tags", None) or []),
        "brief": dict(getattr(row, "brief", None) or {}),
        "seed_files": dict(getattr(row, "seed_files", None) or {}),
        "mentor_benchmark": dict(getattr(row, "mentor_benchmark", None) or {}),
        "evaluation_contract": dict(getattr(row, "evaluation_contract", None) or {}),
    }


async def run_migration(
    *,
    apply: bool,
    all_statuses: bool = False,
    role_repo: Any = None,
    agent_repo: Any = None,
    agent_ids_by_role: Mapping[str, list[Any]] | None = None,
) -> dict[str, Any]:
    """扫描角色并（可选）写库；返回汇总字典（可 JSON 序列化）。"""
    own_session = role_repo is None
    if own_session:
        from app.shared.infra.db import session_scope
        from app.strategy.infrastructure.repository import SqlRoleRepository

        async with session_scope() as session:
            role_repo = SqlRoleRepository(session)
            plans, skipped, agents_map = await _collect_plans(
                role_repo, all_statuses, session=session
            )
            summary = await _apply_plans(
                role_repo,
                session,
                plans,
                skipped,
                agents_map,
                apply=apply,
                bind_agent_repo=True,
            )
            return summary

    plans, skipped, agents_map = await _collect_plans(
        role_repo, all_statuses, session=None
    )
    if agent_ids_by_role is not None:
        agents_map = {
            str(name): list(ids) for name, ids in agent_ids_by_role.items()
        }
    return await _apply_plans(
        role_repo,
        None,
        plans,
        skipped,
        agents_map,
        apply=apply,
        agent_repo=agent_repo,
        bind_agent_repo=False,
    )


async def _collect_plans(
    role_repo: Any, all_statuses: bool, *, session: Any = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[Any]]]:
    roles = await role_repo.list(include_private=True)
    plans: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for role in roles:
        if not all_statuses and getattr(role, "status", "active") != "active":
            skipped.append({"name": getattr(role, "name", ""), "reason": "status!=active"})
            continue
        plans.append(build_role_plan(_row_payload(role)))
    agents_map: dict[str, list[Any]] = {}
    if session is not None:
        from sqlalchemy import select

        from app.identity.infrastructure.models import Agent

        rows = (
            await session.execute(
                select(Agent.role, Agent.id).where(Agent.deleted_at.is_(None))
            )
        ).all()
        for role_name, agent_id in rows:
            agents_map.setdefault(str(role_name), []).append(agent_id)
    return plans, skipped, agents_map


async def _apply_plans(
    role_repo: Any,
    session: Any,
    plans: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    agents_map: Mapping[str, list[Any]],
    *,
    apply: bool,
    agent_repo: Any = None,
    bind_agent_repo: bool = False,
) -> dict[str, Any]:
    agents_checked = 0
    agents_seeded: list[dict[str, Any]] = []
    agent_errors: list[dict[str, Any]] = []
    roles_changed = 0

    if apply and bind_agent_repo and session is not None:
        from app.agent.infrastructure.sql_repository import SqlAgentRepository

        agent_repo = SqlAgentRepository(session)

    for plan in plans:
        bound = list(agents_map.get(plan["name"], []))
        agents_checked += len(bound)
        plan_summary = {
            "name": plan["name"],
            "mode": plan["mode"],
            "changed": plan["changed"],
            "added_files": plan["added_files"],
            "added_contract_keys": plan["added_contract_keys"],
            "generated_files": plan["generated_files"],
            "bound_agents": [str(agent_id) for agent_id in bound],
        }
        if apply:
            try:
                changed = await apply_role_plan(role_repo, plan)
                if changed:
                    roles_changed += 1
                if bound and agent_repo is not None:
                    seeded = await seed_agents_for_role(
                        agent_repo, bound, plan["seed_files"]
                    )
                    agents_seeded.extend(seeded["seeded"])
                    agent_errors.extend(seeded["errors"])
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响其它角色
                plan_summary["error"] = str(exc)
        plans_out = plan_summary
        plan["summary"] = plans_out

    return {
        "mode": "apply" if apply else "dry-run",
        "roles_scanned": len(plans) + len(skipped),
        "roles_planned": len(plans),
        "roles_changed": roles_changed if apply else sum(1 for p in plans if p["changed"]),
        "roles_unchanged": sum(1 for p in plans if not p["changed"]),
        "roles_skipped": skipped,
        "roles": [plan["summary"] for plan in plans],
        "agents_checked": agents_checked,
        "agents_seeded": agents_seeded,
        "agent_errors": agent_errors,
    }


async def _amain(args: argparse.Namespace) -> int:
    from app.shared.infra.db import dispose_engine

    try:
        summary = await run_migration(apply=args.apply, all_statuses=args.all_statuses)
    finally:
        await dispose_engine()
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="旧角色 seed_files 补全（默认 dry-run）")
    parser.add_argument(
        "--apply", action="store_true", help="写库（默认只 dry-run 打印计划）"
    )
    parser.add_argument(
        "--all-statuses",
        action="store_true",
        help="包含 draft 等非 active 角色（默认只看 status=active）",
    )
    args = parser.parse_args(argv)
    return asyncio.run(_amain(args))


if __name__ == "__main__":
    raise SystemExit(main())
