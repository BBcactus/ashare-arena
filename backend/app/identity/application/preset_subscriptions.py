"""角色 / 打法「带出」的预设事件订阅（item 137）。

**预设只是默认值，不是规则**：绑定角色时把该角色的预设写进 `wake_policy`，之后用户与
agent 照常用 `subscription_update` / REST 增删，这里不再插手。因此本模块只有两个动作：

- `ApplyRolePresetSubscriptions`：绑定/切换角色时用。**当前订阅为空才写**；已有订阅
  一律不动，只回 `suggested` 让前端提示「角色建议再订阅这几条」。
- `DescribeAgentPresets`：读订阅时给每条订阅标来源（角色预设 / 打法预设 / 手动），
  顺便算「还没采纳的建议」。来源是**尽力而为**：同一 pattern 同时在角色与打法里时
  记角色（角色是主，打法只补动作层面的两三条）。

三条口径（写进 `docs/event-catalog.md`，改这里先改文档）：

1. **角色 ∪ 打法，去重保序**：角色必选、打法可选，角色表达性格与仓位，打法补动作；
2. **带出时附 P0 安全底线**：空订阅的 agent 若只吃到「涨停/炸板」，就收不到 owner
   指令（`human.directive`）、熔断（`system.kill_switch`）与亏损上限提醒——按角色
   定制订阅不能顺手把安全网剪掉；
3. **`schedule.*` 不进预设**：节律事件只有 agent 自己声明 agenda 后才定向发出
   （item 110），塞进去等于订阅了一个永远不来的事件。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from app.identity.domain.ports import RolePresetPort
from app.shared.events.domain.catalog import (
    EVENT_SEVERITY,
    P0_SUBSCRIPTIONS,
    REQUIRED_SUBSCRIPTIONS,
    is_registered,
)
from app.shared.events.domain.matching import match_type
from app.shared.events.domain.models import WakePolicyRecord
from app.shared.events.domain.ports import EventStorePort

#: 带出预设时总要附上的 P0 安全底线（owner 指令 / 熔断 / 亏损上限 / 计划失效…）。
SAFETY_FLOOR: tuple[str, ...] = P0_SUBSCRIPTIONS

#: 没有策略行时的默认优先级（与 `shared/events/application/subscription.py` 同口径）。
DEFAULT_PRIORITY = 2


def merge_presets(*groups: list[str] | None) -> list[str]:
    """并集去重保序，顺手丢掉未注册的 pattern（脏数据不该把绑定角色变成 500）。"""
    merged: list[str] = []
    for group in groups:
        for pattern in group or []:
            if not isinstance(pattern, str):
                continue
            cleaned = pattern.strip()
            if cleaned and _known_pattern(cleaned) and cleaned not in merged:
                merged.append(cleaned)
    return merged


def uncovered_presets(preset: list[str], current: list[str]) -> list[str]:
    """预设里**当前订阅没覆盖到**的部分（`market.*` 已经覆盖的 `market.limit_up` 不算缺）。"""
    return [item for item in preset if not any(match_type(c, item) for c in current)]


def classify_sources(
    on: list[str], role_presets: list[str], playbook_presets: list[str]
) -> dict[str, list[str]]:
    """按来源分组：角色优先于打法，两边都没有的算手动。"""
    sources: dict[str, list[str]] = {"role": [], "playbook": [], "manual": []}
    for pattern in on:
        if pattern in role_presets:
            sources["role"].append(pattern)
        elif pattern in playbook_presets:
            sources["playbook"].append(pattern)
        else:
            sources["manual"].append(pattern)
    return sources


@dataclass(slots=True)
class _PresetView:
    role_preset: list[str]
    playbook_preset: list[str]
    preset: list[str]


async def _resolve_presets(
    presets: RolePresetPort, *, role: str, playbook_id: int | None
) -> _PresetView:
    role_preset = merge_presets(await presets.role_presets(role))
    playbook_preset = merge_presets(await presets.playbook_presets(playbook_id))
    return _PresetView(
        role_preset=role_preset,
        playbook_preset=playbook_preset,
        preset=merge_presets(role_preset, playbook_preset),
    )


@dataclass(slots=True)
class ApplyRolePresetSubscriptions:
    """绑定/切换角色（或换打法）后，按预设带出订阅。

    `budget` / `priority` 只在**没有策略行**时用（有行时任凭原值，绝不覆盖）；
    调用方负责提交事务（与改 agent 的那次 commit 同一事务）。
    """

    events: EventStorePort
    presets: RolePresetPort

    async def execute(
        self,
        *,
        agent_id: UUID,
        role: str,
        playbook_id: int | None = None,
        priority: int = DEFAULT_PRIORITY,
        budget: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        view = await _resolve_presets(self.presets, role=role, playbook_id=playbook_id)
        current = await self._load(agent_id)
        base = {
            "role": role,
            "role_preset": view.role_preset,
            "playbook_preset": view.playbook_preset,
            "preset": view.preset,
        }

        if current is not None and current.subscribe_on:
            # 已有订阅：不覆盖，只给建议（前端「一键采用」按差集合并）。
            return {
                **base,
                "applied": [],
                "suggested": uncovered_presets(view.preset, current.subscribe_on),
            }

        if not view.preset:
            # 角色/打法都没配预设：什么都不做，也不写一条只有安全底线的订阅。
            return {**base, "applied": [], "suggested": []}

        # 不可退订的类型（配置变更通知）也一起带出：预设是新 agent 唯一的订阅来源。
        on = merge_presets(view.preset, list(SAFETY_FLOOR), list(REQUIRED_SUBSCRIPTIONS))
        await self.events.upsert_policy(
            WakePolicyRecord(
                agent_id=agent_id,
                subscribe_on=on,
                subscribe_where=dict(current.subscribe_where) if current else {},
                priority=current.priority if current else priority,
                budget=dict(current.budget) if current else dict(budget or {}),
            )
        )
        return {**base, "applied": on, "suggested": []}

    async def _load(self, agent_id: UUID) -> WakePolicyRecord | None:
        policies = await self.events.list_policies(agent_ids=[agent_id])
        return policies[0] if policies else None


@dataclass(slots=True)
class DescribeAgentPresets:
    """读订阅时的来源标注 + 未采纳建议（`GET /my/agents/{id}/subscription` 用）。"""

    presets: RolePresetPort

    async def execute(
        self, *, role: str, playbook_id: int | None, on: list[str]
    ) -> dict[str, Any]:
        view = await _resolve_presets(self.presets, role=role, playbook_id=playbook_id)
        return {
            "role": role,
            "role_preset": view.role_preset,
            "playbook_preset": view.playbook_preset,
            "preset": view.preset,
            "sources": classify_sources(on, view.role_preset, view.playbook_preset),
            "suggested_subscriptions": uncovered_presets(view.preset, on),
        }


def _known_pattern(pattern: str) -> bool:
    """已注册类型，或至少命中一个已注册类型的 `域.*` 通配。"""
    if is_registered(pattern):
        return True
    if pattern.endswith(".*"):
        prefix = pattern[:-1]
        return any(event_type.startswith(prefix) for event_type in EVENT_SEVERITY)
    return False


__all__ = [
    "SAFETY_FLOOR",
    "ApplyRolePresetSubscriptions",
    "DescribeAgentPresets",
    "classify_sources",
    "merge_presets",
    "uncovered_presets",
]