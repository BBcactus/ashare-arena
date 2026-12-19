"""逐 agent ACP 模型选择的读写与观测上报用例。

- 选择值只来自 owner 的显式写；读取/写入都必须通过执行端最近一次握手观测。
- 观测与选择分列保存：上报目录不会覆盖用户选择，改选择不会动会话映射。
- 真正生效在 listener 的下一轮（`session/set_config_option`），服务端不谎称已生效。
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from app.agent.domain.model_selection import (
    build_model_selection_view,
    normalize_selected_value,
    observation_payload,
    require_selectable,
)
from app.agent.domain.ports import ModelSelectionRepositoryPort
from app.agent.listener.acp.transport import normalize_config_options


class GetModelSelection:
    def __init__(self, repository: ModelSelectionRepositoryPort) -> None:
        self.repository = repository

    async def execute(self, *, agent_id: UUID) -> dict[str, Any]:
        record = await self.repository.get_model_selection(agent_id=agent_id)
        return build_model_selection_view(record)


class SetModelSelection:
    def __init__(self, repository: ModelSelectionRepositoryPort) -> None:
        self.repository = repository

    async def execute(self, *, agent_id: UUID, value: Any) -> dict[str, Any]:
        selected = normalize_selected_value(value)
        current = await self.repository.get_model_selection(agent_id=agent_id)
        view = build_model_selection_view(current)
        require_selectable(view, selected)
        await self.repository.set_model_selection(agent_id=agent_id, value=selected)
        updated = await self.repository.get_model_selection(agent_id=agent_id)
        result = build_model_selection_view(updated)
        result["message"] = "已保存；从下一轮生效，当前轮不受影响"
        return result


class ReportModelOptions:
    """listener 每轮握手后上报执行端广告的 configOptions（含「未观测」事实）。"""

    def __init__(self, repository: ModelSelectionRepositoryPort) -> None:
        self.repository = repository

    async def execute(
        self,
        *,
        agent_id: UUID,
        config_options: Any,
        observed: bool,
        transport: str = "",
        cli: str = "",
        at: float | None = None,
    ) -> dict[str, Any]:
        normalized = normalize_config_options(config_options)
        observation = observation_payload(
            config_options=normalized,
            observed=bool(observed),
            transport=transport,
            cli=cli,
            at=time.time() if at is None else at,
        )
        await self.repository.report_model_options(agent_id=agent_id, **observation)
        record = await self.repository.get_model_selection(agent_id=agent_id)
        view = build_model_selection_view(record)
        return {
            "supported": view["supported"],
            "status": view["status"],
            "reason": view["reason"],
            "observed": bool(observed),
            "observed_at": view["observed_at"],
            "selected_value": view["selected_value"],
            "selection_valid": view["selection_valid"],
        }


async def load_model_selection_view(
    session: Any, *, agent_id: UUID
) -> dict[str, Any]:
    """server prompt snapshot 用：按当前 agent 读选择视图。"""
    from app.agent.infrastructure.model_selection import SqlModelSelectionRepository

    record = await SqlModelSelectionRepository(session).get_model_selection(agent_id=agent_id)
    return build_model_selection_view(record)


def model_selection_snapshot(view: Mapping[str, Any] | None) -> dict[str, Any]:
    """只把本轮需要的选择事实写进 snapshot（不塞完整目录）。"""
    if not isinstance(view, Mapping):
        return {}
    return {
        "selected_value": view.get("selected_value") if isinstance(view.get("selected_value"), str) else None,
        "supported": bool(view.get("supported", False)),
        "status": str(view.get("status") or "unknown"),
        "selection_valid": bool(view.get("selection_valid", True)),
    }


__all__ = [
    "GetModelSelection",
    "ReportModelOptions",
    "SetModelSelection",
    "load_model_selection_view",
    "model_selection_snapshot",
]
