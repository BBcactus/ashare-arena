"""源目录管理用例（P1 管理 API）：看矩阵、改源开关、改能力开关/优先级。

代码目录（源、能力、方法、adapter）是事实源，本层只能改 DB 物化的运行期可调项。
写操作由基础设施适配器在同一个 session 里落 `audit_log`（append-only）：
- 源级：`datasource.source_update`
- 能力级：`datasource.route_update`
"""
from __future__ import annotations

from typing import Any

from app.marketdata.domain.source_catalog import (
    CapabilityView,
    SourceCatalogAdminPort,
    SourceView,
)
from app.marketdata.domain.source_health import SourceHealth, SourceHealthStorePort
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.time import now_cn, to_beijing_iso

PRIORITY_MIN = 1
PRIORITY_MAX = 1000
NOTES_MAX_LENGTH = 500

HEALTH_NOTE = "健康快照来自内存权威副本（P2 起接线）；探活任务每轮落内存，15 秒批量入库"


def _health_item(row: SourceHealth) -> dict[str, Any]:
    return {
        "capability": row.capability.value,
        "status": row.status,
        "consecutive_failures": row.consecutive_failures,
        "consecutive_successes": row.consecutive_successes,
        "latency_ms_ewma": row.latency_ms_ewma,
        "last_ok_at": to_beijing_iso(row.last_ok_at) if row.last_ok_at else None,
        "last_error_at": to_beijing_iso(row.last_error_at) if row.last_error_at else None,
        "last_error_kind": row.last_error_kind,
        "cooldown_until": (
            to_beijing_iso(row.cooldown_until) if row.cooldown_until else None
        ),
        "last_probe_at": (
            to_beijing_iso(row.last_probe_at) if row.last_probe_at else None
        ),
        "switches_24h": row.switches_24h,
        "updated_at": to_beijing_iso(row.updated_at) if row.updated_at else None,
        "detail": dict(row.detail or {}),
    }


def _capability_item(item: CapabilityView) -> dict[str, Any]:
    return {
        "capability": item.capability.value,
        "enabled": item.enabled,
        "priority": item.priority,
        "equivalence": item.equivalence,
        "limitations": list(item.limitations),
        "min_rows": item.min_rows,
        "allow_empty": item.allow_empty,
    }


def _source_item(
    item: SourceView, health: dict[tuple[str, DataCapability], SourceHealth] | None
) -> dict[str, Any]:
    rows = [
        _health_item(health[(item.name, cap.capability)])
        for cap in item.capabilities
        if health is not None and (item.name, cap.capability) in health
    ]
    return {
        "name": item.name,
        "label": item.label,
        "enabled": item.enabled,
        "priority": item.priority,
        "capabilities": [_capability_item(cap) for cap in item.capabilities],
        "health": rows or None,
        "health_note": HEALTH_NOTE,
    }


def _route_item(capability: DataCapability, sources: list[SourceView]) -> dict[str, Any]:
    ordered = sorted(
        (
            (source, source.capability(capability))
            for source in sources
            if source.capability(capability) is not None
        ),
        key=lambda pair: (pair[1].priority if pair[1] else 0, pair[0].name),
    )
    return {
        "capability": capability.value,
        "sources": [source.name for source, _ in ordered],
        "enabled_sources": [
            source.name
            for source, cap in ordered
            if source.enabled and cap is not None and cap.enabled
        ],
    }


class ListSources:
    """源 × 能力矩阵 + 每个能力的生效路由顺序（enabled 过滤前的完整链路也给出）。"""

    def __init__(
        self, catalog: SourceCatalogAdminPort, *, health: SourceHealthStorePort | None = None
    ) -> None:
        self._catalog = catalog
        self._health = health

    async def execute(self) -> dict[str, Any]:
        sources = await self._catalog.sources()
        snapshot = (
            {(row.source, row.capability): row for row in self._health.snapshot()}
            if self._health is not None
            else None
        )
        capabilities = sorted(
            {cap.capability for source in sources for cap in source.capabilities},
            key=lambda item: item.value,
        )
        return {
            "items": [_source_item(source, snapshot) for source in sources],
            "routes": [_route_item(cap, sources) for cap in capabilities],
            "as_of": now_cn().isoformat(),
            "health_baseline": HEALTH_NOTE,
        }


def _require_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise InvalidArgument(
            f"{field} 必须是布尔值",
            code="datasource.invalid_param",
            detail={"field": field, "value": value},
        )
    return value


def _require_priority(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidArgument(
            "priority 必须是整数",
            code="datasource.invalid_param",
            detail={"field": "priority", "value": value},
        )
    if not PRIORITY_MIN <= value <= PRIORITY_MAX:
        raise InvalidArgument(
            f"priority 应在 {PRIORITY_MIN}–{PRIORITY_MAX} 之间",
            code="datasource.invalid_param",
            detail={"field": "priority", "value": value},
        )
    return value


class UpdateSource:
    """改源级开关/备注；`enabled` 与 `notes` 至少给一个。"""

    def __init__(self, catalog: SourceCatalogAdminPort) -> None:
        self._catalog = catalog

    async def execute(
        self,
        name: str,
        *,
        enabled: Any = None,
        notes: Any = None,
        actor_id: str,
        actor_name: str,
    ) -> dict[str, Any]:
        if enabled is None and notes is None:
            raise InvalidArgument(
                "没有要修改的字段（enabled / notes 至少给一个）",
                code="datasource.params_required",
            )
        current = {item.name: item for item in await self._catalog.sources()}
        source = current.get(name)
        if source is None:
            raise NotFound(
                f"数据源 {name!r} 不存在",
                code="datasource.source_not_found",
            )
        if notes is not None:
            if not isinstance(notes, str):
                raise InvalidArgument(
                    "notes 必须是字符串", code="datasource.invalid_param"
                )
            if len(notes) > NOTES_MAX_LENGTH:
                raise InvalidArgument(
                    f"notes 不能超过 {NOTES_MAX_LENGTH} 字",
                    code="datasource.invalid_param",
                )
        view = await self._catalog.set_source(
            name,
            enabled=source.enabled if enabled is None else _require_bool(enabled, "enabled"),
            notes=notes,
            actor_id=actor_id,
            actor_name=actor_name,
        )
        return _source_item(view, None)


class UpdateSourceCapability:
    """改「源 × 能力」的开关与优先级（数字越小越先被路由到）。"""

    def __init__(self, catalog: SourceCatalogAdminPort) -> None:
        self._catalog = catalog

    async def execute(
        self,
        source: str,
        capability: str,
        *,
        enabled: Any = None,
        priority: Any = None,
        actor_id: str,
        actor_name: str,
    ) -> dict[str, Any]:
        try:
            cap = DataCapability(capability)
        except ValueError:
            allowed = ", ".join(item.value for item in DataCapability)
            raise InvalidArgument(
                f"未知能力 {capability!r}（可用：{allowed}）",
                code="datasource.capability_not_found",
            ) from None
        if enabled is None and priority is None:
            raise InvalidArgument(
                "没有要修改的字段（enabled / priority 至少给一个）",
                code="datasource.params_required",
            )
        current = None
        for item in await self._catalog.sources():
            if item.name == source:
                current = item.capability(cap)
                break
        if current is None:
            raise NotFound(
                f"数据源 {source!r} 未声明 {cap.value} 能力",
                code="datasource.capability_not_found",
            )
        view = await self._catalog.set_capability(
            source,
            cap,
            enabled=current.enabled if enabled is None else _require_bool(enabled, "enabled"),
            priority=current.priority if priority is None else _require_priority(priority),
            actor_id=actor_id,
            actor_name=actor_name,
        )
        return _capability_item(view)
