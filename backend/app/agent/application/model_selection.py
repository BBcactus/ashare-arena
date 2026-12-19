"""逐 agent ACP 模型选择的读写、观测上报与目录预检刷新用例（item 551）。

- 选择值只来自 owner 的显式写；读取/写入都必须通过执行端最近一次握手观测。
- 观测与选择分列保存：上报目录不会覆盖用户选择，改选择不会动会话映射。
- 真正生效在 listener 的下一轮（`session/set_config_option`），服务端不谎称已生效。
- 观测来源区分对话轮 `turn_session` 与空闲预检 `preflight_session_options`；
  写入按 `observed_at` 新者为准，旧观测/延迟重投不会覆盖更新的预检结果。
- 手动刷新只登记请求时间戳（60s 冷却 + 能力门控），由 listener 下一次心跳领取并回执；
  不支持预检的执行端（DSH 等）明确拒绝，不伪造刷新。
"""

from __future__ import annotations

import math
import time
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from app.agent.domain.model_selection import (
    OBSERVED_SOURCE_TURN,
    PREFLIGHT_CAPABILITY,
    REFRESH_COOLDOWN_SECONDS,
    build_model_selection_view,
    listener_supports_preflight,
    normalize_selected_value,
    observation_payload,
    require_selectable,
)
from app.agent.domain.ports import ModelSelectionRepositoryPort
from app.agent.listener.acp.preflight import PREFLIGHT_CLIS
from app.agent.listener.acp.transport import normalize_config_options
from app.shared.kernel.errors import Conflict, RateLimited


async def _decorate(
    repository: ModelSelectionRepositoryPort,
    record: Mapping[str, Any],
    *,
    capabilities: list[str] | None = None,
) -> dict[str, Any]:
    """视图 + 「认领方 listener 是否支持目录预检」能力位（未上报 = False）。"""
    caps = (
        capabilities
        if capabilities is not None
        else await repository.listener_capabilities(agent_id=record["agent_id"])
    )
    view = build_model_selection_view(record)
    view["preflight_supported"] = listener_supports_preflight(caps)
    return view


class GetModelSelection:
    def __init__(self, repository: ModelSelectionRepositoryPort) -> None:
        self.repository = repository

    async def execute(self, *, agent_id: UUID) -> dict[str, Any]:
        record = await self.repository.get_model_selection(agent_id=agent_id)
        return await _decorate(self.repository, record)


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
        result = await _decorate(self.repository, updated)
        result["message"] = "已保存；从下一轮生效，当前轮不受影响"
        return result


class ClearModelSelection:
    """清除 owner 模型覆盖，恢复跟随本地默认（幂等，不动观测缓存/会话映射）。"""

    def __init__(self, repository: ModelSelectionRepositoryPort) -> None:
        self.repository = repository

    async def execute(self, *, agent_id: UUID) -> dict[str, Any]:
        current = await self.repository.get_model_selection(agent_id=agent_id)
        raw = current.get("selected_value")
        had_override = isinstance(raw, str) and bool(raw.strip())
        await self.repository.clear_model_selection(agent_id=agent_id)
        updated = await self.repository.get_model_selection(agent_id=agent_id)
        result = await _decorate(self.repository, updated)
        result["cleared"] = had_override
        result["message"] = (
            "已清除模型覆盖，恢复跟随本地默认；从下一轮生效"
            if had_override
            else "当前已跟随本地默认，无需清除"
        )
        return result


class ReportModelOptions:
    """listener 握手后上报执行端广告的 configOptions（含来源与「未观测」事实）。"""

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
        source: str = OBSERVED_SOURCE_TURN,
    ) -> dict[str, Any]:
        normalized = normalize_config_options(config_options)
        observation = observation_payload(
            config_options=normalized,
            observed=bool(observed),
            transport=transport,
            cli=cli,
            at=time.time() if at is None else at,
            source=source,
        )
        applied = await self.repository.report_model_options(
            agent_id=agent_id,
            config_options=observation["config_options"],
            observed=observation["observed"],
            observed_at=observation["observed_at"],
            transport=observation["transport"],
            cli=observation["cli"],
            source=observation["source"],
        )
        record = await self.repository.get_model_selection(agent_id=agent_id)
        view = await _decorate(self.repository, record)
        return {
            "supported": view["supported"],
            "status": view["status"],
            "reason": view["reason"],
            "observed": bool(observed),
            "observed_at": view["observed_at"],
            "observed_source": view["observed_source"],
            "selected_value": view["selected_value"],
            "selection_valid": view["selection_valid"],
            "applied": bool(applied),
        }


class RequestModelRefresh:
    """owner 手动刷新模型目录：能力门控 + 60s 冷却，只登记请求，不阻塞等结果。"""

    def __init__(self, repository: ModelSelectionRepositoryPort) -> None:
        self.repository = repository

    async def execute(
        self, *, agent_id: UUID, cli: str | None, now: float | None = None
    ) -> dict[str, Any]:
        if cli not in PREFLIGHT_CLIS:
            raise Conflict(
                "当前执行端不支持模型目录预检；目录由下一轮对话握手观测",
                detail={"cli": cli or "", "preflight_supported": False},
            )
        caps = await self.repository.listener_capabilities(agent_id=agent_id)
        if not listener_supports_preflight(caps):
            raise Conflict(
                "认领方 listener 尚未上报模型目录预检能力；升级并重启 listener 后再刷新",
                detail={
                    "cli": cli,
                    "preflight_supported": False,
                    "capability": PREFLIGHT_CAPABILITY,
                },
            )
        at = time.time() if now is None else float(now)
        applied = await self.repository.request_model_refresh(
            agent_id=agent_id, at=at, cooldown_seconds=REFRESH_COOLDOWN_SECONDS
        )
        record = await self.repository.get_model_selection(agent_id=agent_id)
        view = await _decorate(self.repository, record, capabilities=caps)
        if applied is None:
            requested = record.get("refresh_requested_at")
            if isinstance(requested, (int, float)) and not isinstance(requested, bool):
                retry_after = max(0.0, REFRESH_COOLDOWN_SECONDS - (at - float(requested)))
            else:
                retry_after = REFRESH_COOLDOWN_SECONDS
            retry_after = round(retry_after, 1)
            raise RateLimited(
                "模型目录刷新过于频繁，请稍后再试",
                retry_after=retry_after,
                detail={"retry_after_seconds": max(1, math.ceil(retry_after))},
            )
        view["message"] = (
            "已请求执行端预检模型目录；listener 下一次心跳（≤30s）后执行，结果自动回填"
        )
        return view


async def heartbeat_model_refresh(
    session: Any, *, agent_id: UUID, ack_at: float | None
) -> float | None:
    """listener 心跳：确认它已处理到的刷新请求，并返回仍待处理的请求时间戳。

    - `ack_at` 是 listener 从上一拍心跳响应里拿到的 `model_catalog_refresh_at`；
    - 返回值即下一拍心跳响应里的 `model_catalog_refresh_at`（None = 无待处理请求）。
    """
    from app.agent.infrastructure.model_selection import SqlModelSelectionRepository

    repository = SqlModelSelectionRepository(session)
    if ack_at is not None and ack_at >= 0:
        await repository.ack_model_refresh(agent_id=agent_id, acked_at=float(ack_at))
    record = await repository.get_model_selection(agent_id=agent_id)
    requested = record.get("refresh_requested_at")
    acked = record.get("refresh_acked_at")
    if (
        isinstance(requested, (int, float))
        and not isinstance(requested, bool)
        and (
            not isinstance(acked, (int, float))
            or isinstance(acked, bool)
            or requested > acked
        )
    ):
        return float(requested)
    return None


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
    "ClearModelSelection",
    "GetModelSelection",
    "ReportModelOptions",
    "RequestModelRefresh",
    "SetModelSelection",
    "heartbeat_model_refresh",
    "load_model_selection_view",
    "model_selection_snapshot",
]
