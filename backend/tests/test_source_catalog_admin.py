"""源目录管理用例（P1 管理 API）：矩阵/路由顺序 + 参数校验 + 局部更新语义。

不连库：`FakeCatalog` 是 `SourceCatalogAdminPort` 的内存实现，只记录写调用，
行级审计由 infrastructure 适配器负责（`tests/test_source_catalog_seed.py` 覆盖真库）。
"""
from __future__ import annotations

import pytest

from app.marketdata.domain.source_catalog import (
    BuiltinSourceCatalog,
    CapabilityView,
    SourceCatalogAdminPort,
    SourceView,
)
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.system.application.source_catalog import (
    ListSources,
    UpdateSource,
    UpdateSourceCapability,
)

ACTOR_ID = "admin-user-1"
ACTOR_NAME = "admin:alice"


class FakeCatalog(SourceCatalogAdminPort):
    def __init__(self, sources: list[SourceView]) -> None:
        self._sources = {item.name: item for item in sources}
        self.set_source_calls: list[dict[str, object]] = []
        self.set_capability_calls: list[dict[str, object]] = []

    async def sources(self) -> list[SourceView]:
        return list(self._sources.values())

    async def source_order(self, capability: DataCapability) -> list[str]:
        matched = [
            item
            for item in self._sources.values()
            if item.enabled and item.capability(capability) is not None
            and item.capability(capability).enabled  # type: ignore[union-attr]
        ]
        matched.sort(key=lambda item: item.capability(capability).priority)  # type: ignore[union-attr]
        return [item.name for item in matched]

    async def endpoint_options(self, capability: DataCapability) -> list[str]:
        return await self.source_order(capability)

    async def set_source(self, name, *, enabled, notes, actor_id, actor_name):
        self.set_source_calls.append(
            {"name": name, "enabled": enabled, "notes": notes, "actor_id": actor_id}
        )
        return self._sources[name]

    async def set_capability(self, source, capability, *, enabled, priority, actor_id, actor_name):
        self.set_capability_calls.append(
            {
                "source": source,
                "capability": capability,
                "enabled": enabled,
                "priority": priority,
                "actor_id": actor_id,
            }
        )
        cap = self._sources[source].capability(capability)
        assert cap is not None
        return cap


def _capability(
    capability: DataCapability, *, priority: int = 10, enabled: bool = True
) -> CapabilityView:
    return CapabilityView(
        capability=capability,
        equivalence="exact",
        limitations=(),
        min_rows=None,
        allow_empty=False,
        enabled=enabled,
        priority=priority,
    )


def _source(
    name: str, capabilities: list[CapabilityView], *, priority: int = 10
) -> SourceView:
    return SourceView(
        name=name,
        label=name,
        enabled=True,
        priority=priority,
        capabilities=tuple(capabilities),
    )


def _catalog() -> FakeCatalog:
    return FakeCatalog(
        [
            _source("eastmoney", [_capability(DataCapability.QUOTE)], priority=10),
            _source(
                "tencent",
                [
                    _capability(DataCapability.QUOTE, priority=20),
                    _capability(DataCapability.DEPTH, priority=20),
                ],
                priority=20,
            ),
            _source("cls", [_capability(DataCapability.NEWS)], priority=10),
        ]
    )


async def test_list_sources_returns_matrix_and_route_order() -> None:
    data = await ListSources(_catalog()).execute()
    assert [item["name"] for item in data["items"]] == ["eastmoney", "tencent", "cls"]
    quote = next(route for route in data["routes"] if route["capability"] == "quote")
    assert quote["sources"] == ["eastmoney", "tencent"]
    assert quote["enabled_sources"] == ["eastmoney", "tencent"]
    assert data["as_of"]
    assert data["items"][0]["health"] is None


async def test_list_sources_on_builtin_catalog_covers_design() -> None:
    data = await ListSources(BuiltinSourceCatalog()).execute()
    routes = {route["capability"]: route["sources"] for route in data["routes"]}
    assert routes["depth"] == ["tencent"]
    assert routes["news"] == ["cls", "wscn", "ths"]
    assert routes["kline_stock"] == ["eastmoney", "tencent"]


async def test_update_source_requires_at_least_one_field() -> None:
    with pytest.raises(InvalidArgument):
        await UpdateSource(_catalog()).execute(
            "eastmoney", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
        )


async def test_update_source_keeps_current_enabled_when_only_notes_given() -> None:
    catalog = _catalog()
    data = await UpdateSource(catalog).execute(
        "eastmoney", notes="维护中", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
    )
    assert catalog.set_source_calls[0]["enabled"] is True
    assert catalog.set_source_calls[0]["notes"] == "维护中"
    assert data["name"] == "eastmoney"


async def test_update_source_rejects_non_bool_enabled_and_long_notes() -> None:
    with pytest.raises(InvalidArgument):
        await UpdateSource(_catalog()).execute(
            "eastmoney", enabled="yes", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
        )
    with pytest.raises(InvalidArgument):
        await UpdateSource(_catalog()).execute(
            "eastmoney", notes="x" * 501, actor_id=ACTOR_ID, actor_name=ACTOR_NAME
        )


async def test_update_source_unknown_source_is_404() -> None:
    with pytest.raises(NotFound):
        await UpdateSource(_catalog()).execute(
            "nope", enabled=False, actor_id=ACTOR_ID, actor_name=ACTOR_NAME
        )


async def test_update_capability_priority_range_and_partial_update() -> None:
    catalog = _catalog()
    await UpdateSourceCapability(catalog).execute(
        "tencent",
        "quote",
        priority=5,
        actor_id=ACTOR_ID,
        actor_name=ACTOR_NAME,
    )
    call = catalog.set_capability_calls[0]
    assert call["priority"] == 5
    assert call["enabled"] is True, "只改 priority 时 enabled 保持原值"

    for bad in (0, 1001, True, "5"):
        with pytest.raises(InvalidArgument):
            await UpdateSourceCapability(_catalog()).execute(
                "tencent",
                "quote",
                priority=bad,
                actor_id=ACTOR_ID,
                actor_name=ACTOR_NAME,
            )


async def test_update_capability_rejects_unknown_capability_or_source() -> None:
    with pytest.raises(InvalidArgument):
        await UpdateSourceCapability(_catalog()).execute(
            "tencent",
            "no_such_capability",
            enabled=False,
            actor_id=ACTOR_ID,
            actor_name=ACTOR_NAME,
        )
    with pytest.raises(NotFound):
        await UpdateSourceCapability(_catalog()).execute(
            "cls",
            "depth",
            enabled=False,
            actor_id=ACTOR_ID,
            actor_name=ACTOR_NAME,
        )
