"""P5.5 批量采集按能力换端口 + 无备源健康记账的回归测试。

钉四件事：
1. `run_sync` 里**有等价备源**的任务交给 `container.source_*`：routed 原样传入，
   legacy 补一层「成功即记源」代理（不改 container 的公开端口身份）；
2. **无等价源**的任务（lhb/margin/flows/themes/float-shares）继续直连东财，
   但包 `HealthTaggedPort`，成功/失败进内存健康存储；
3. 健康记账**不逐请求 flush**——落库留给调度器 15s 的批量 flush；
4. 断东财时 `RoutedMinutePort` / `RoutedOverseasPort` 能漂到 sina / 腾讯，
   且 provenance 记的是真正出数的源。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

import pytest

from app.marketdata.application import sync_runner
from app.marketdata.application.source_router import RouteSelector, SourceRouter
from app.marketdata.domain.source_health import InMemorySourceHealthStore
from app.marketdata.infrastructure.provenance import (
    HealthTaggedPort,
    SourceTaggedPort,
    current_source,
)
from app.marketdata.infrastructure.routed_ports import (
    RoutedMinutePort,
    RoutedOverseasPort,
    RoutedSnapshotPort,
)
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.result import missing, ok

TRADE_DATE = date(2026, 12, 1)

#: run_sync 里的同步用例 -> 它收到的端口在 captured 里的键
_SYNC_CLASSES = {
    "SyncStockFlows": "flows",
    "SyncStockThemes": "themes",
    "SyncMinuteBars": "minute",
    "SyncSealSnapshot": "seal",
    "SyncPools": "pools",
    "SyncSprintPool": "sprint",
    "SyncZtReasons": "reasons",
    "SyncLhb": "lhb",
    "SyncSectorDaily": "sector",
    "SyncSectorFlowHistory": "sector-flow",
    "SyncSectorMembers": "members",
    "SyncOverseasKline": "overseas",
    "SyncMarginTrade": "margin",
    "SyncSecurities": "float-shares",
}

_ALL_WHAT = list(_SYNC_CLASSES.values())


class _FakeContainer:
    """run_sync 需要的容器面：端口 + 健康存储 + 主源。"""

    def __init__(self, *, routed: bool) -> None:
        self.routed = routed
        self.primary_name = "eastmoney"
        self.eastmoney = object()
        self.ths = object()
        self.calendar = object()
        self.health_store = InMemorySourceHealthStore()
        self.source_snapshot_port = object()
        self.source_minute_port = object()
        self.source_overseas_port = object()
        self.source_kline_port = object()
        self.source_emotion = object()


def _spy(task: str, captured: dict[str, Any]) -> type:
    class _Spy:
        def __init__(self, port: Any, *args: Any, **kwargs: Any) -> None:
            captured[task] = port

        async def execute(self, *args: Any, **kwargs: Any) -> Any:
            return ok({}, evidence="spy")

    return _Spy


def _run(monkeypatch: pytest.MonkeyPatch, container: _FakeContainer) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    for cls_name, task in _SYNC_CLASSES.items():
        monkeypatch.setattr(sync_runner, cls_name, _spy(task, captured))
    class LocalRepo:
        async def rebuild_sector_daily_local(self, start, end, *, ingested_at, apply=True):
            captured["local_range"] = (start, end)
            return {"rows": 0, "gaps": []}

        async def refresh_sector_daily_metrics(self, trade_date, *, kinds=None):
            return {}

        async def commit(self):
            pass

    monkeypatch.setattr(sync_runner, "SqlSyncRepository", lambda session: LocalRepo())

    @asynccontextmanager
    async def scope():
        yield object()

    asyncio.run(
        sync_runner.run_sync(
            container,  # type: ignore[arg-type]
            _ALL_WHAT,
            trade_date=TRADE_DATE,
            universe=["600000"],
            session_scope=scope,
            seal_slot="14:55",
        )
    )
    return captured


def test_routed_batch_tasks_use_container_source_ports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有备源的任务在 routed 下原样拿到 container.source_*（路由器自己记账）。"""
    container = _FakeContainer(routed=True)
    captured = _run(monkeypatch, container)

    for task in ("pools", "sprint", "sector", "sector-flow", "members", "seal"):
        assert captured[task] is container.source_snapshot_port, task
    assert "local_range" in captured
    assert captured["minute"] is container.source_minute_port
    assert captured["overseas"] is container.source_overseas_port


def test_legacy_batch_tasks_keep_provenance_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """legacy 下 container.source_* 是裸主源，交给用例前补记源代理。"""
    container = _FakeContainer(routed=False)
    captured = _run(monkeypatch, container)

    for task in ("pools", "sprint", "sector", "sector-flow", "members", "seal"):
        port = captured[task]
        assert isinstance(port, SourceTaggedPort), task
        assert port._port is container.source_snapshot_port, task
    assert captured["minute"]._port is container.source_minute_port
    assert captured["overseas"]._port is container.source_overseas_port


def test_direct_only_tasks_are_health_tagged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无等价源的任务直连东财，但套健康记账（能力对齐各自数据）。"""
    container = _FakeContainer(routed=True)
    captured = _run(monkeypatch, container)

    expected = {
        "flows": DataCapability.STOCK_FLOW,
        "themes": DataCapability.SECTOR_MEMBERS,
        "lhb": DataCapability.LHB,
        "margin": DataCapability.MARGIN,
        "float-shares": DataCapability.SECURITY_MASTER,
    }
    for task, capability in expected.items():
        port = captured[task]
        assert isinstance(port, HealthTaggedPort), task
        assert port._name == "eastmoney"
        assert port._capability is capability
        assert port._health is container.health_store


class _FlakyAdapter:
    def __init__(self) -> None:
        self.mode = "ok"

    async def get_lhb_detail(self, trade_date: date) -> list[str]:
        if self.mode == "blocked":
            raise DataUnavailable("eastmoney 拦截")
        if self.mode == "bad-arg":
            raise InvalidArgument("bad date")
        return ["row"]


class _FlushSpy:
    def __init__(self) -> None:
        self.calls = 0
        self.rows: list[Any] = []

    async def load(self) -> list[Any]:
        return []

    async def flush(self, rows: list[Any]) -> int:
        self.calls += 1
        self.rows.extend(rows)
        return len(rows)


def test_health_tagged_port_records_without_flushing() -> None:
    health = InMemorySourceHealthStore(repository=_FlushSpy())  # type: ignore[arg-type]
    adapter = _FlakyAdapter()
    port = HealthTaggedPort("eastmoney", adapter, DataCapability.LHB, health)

    assert asyncio.run(port.get_lhb_detail(TRADE_DATE)) == ["row"]
    row = health.get("eastmoney", DataCapability.LHB)
    assert row is not None and row.consecutive_successes == 1
    assert row.status == "ok"

    for _ in range(3):
        adapter.mode = "blocked"
        with pytest.raises(DataUnavailable):
            asyncio.run(port.get_lhb_detail(TRADE_DATE))

    assert health.is_cooling("eastmoney", DataCapability.LHB) is True
    # 记账只在内存：repository.flush 要等 15s 调度任务，不能被逐请求触发
    assert health._repository.calls == 0  # type: ignore[union-attr]


def test_health_tagged_port_ignores_non_source_errors() -> None:
    health = InMemorySourceHealthStore()
    adapter = _FlakyAdapter()
    adapter.mode = "bad-arg"
    port = HealthTaggedPort("eastmoney", adapter, DataCapability.LHB, health)

    with pytest.raises(InvalidArgument):
        asyncio.run(port.get_lhb_detail(TRADE_DATE))

    assert health.get("eastmoney", DataCapability.LHB) is None


class _Catalog:
    def __init__(self, order: dict[DataCapability, list[str]]) -> None:
        self._order = order

    async def source_order(self, capability: DataCapability) -> list[str]:
        return list(self._order.get(capability, []))


class _MinuteAdapter:
    def __init__(self, name: str, *, fail: bool) -> None:
        self.name = name
        self.fail = fail
        self.calls = 0

    async def get_minute_bars(
        self, code: str, *, klt: int = 5, count: int = 240
    ) -> list[dict[str, Any]]:
        self.calls += 1
        if self.fail:
            raise DataUnavailable(f"{self.name} down")
        return [{"code": code, "source": self.name, "klt": klt, "count": count}]


class _OverseasAdapter:
    def __init__(self, name: str, *, fail: bool) -> None:
        self.name = name
        self.fail = fail

    async def get_overseas_kline(self, secid: str, *, count: int = 520) -> list[dict[str, Any]]:
        if self.fail:
            raise DataUnavailable(f"{self.name} down")
        return [{"secid": secid, "source": self.name, "count": count}]


class _PoolAdapter:
    def __init__(self, name: str, *, fail: bool) -> None:
        self.name = name
        self.fail = fail

    async def get_zt_pool(self, trade_date: date | None = None) -> list[dict[str, Any]]:
        if self.fail:
            raise DataUnavailable(f"{self.name} down")
        return [{"code": "600000", "source": self.name}]


def _router(
    order: dict[DataCapability, list[str]],
    ports: dict[tuple[DataCapability, str], Any],
    capability: DataCapability,
) -> SourceRouter:
    health = InMemorySourceHealthStore()

    def port_for(name: str, cap: DataCapability) -> Any:
        return ports.get((cap, name))

    selector = RouteSelector(
        _Catalog(order),
        health,
        port_for,
        ttl_seconds=0,
        min_dwell_seconds=0,
        enabled_capabilities={capability},
    )
    return SourceRouter(selector, health)


def test_minute_fails_over_to_sina_with_provenance() -> None:
    east = _MinuteAdapter("eastmoney", fail=True)
    sina = _MinuteAdapter("sina", fail=False)
    router = _router(
        {DataCapability.MINUTE: ["eastmoney", "sina"]},
        {(DataCapability.MINUTE, "eastmoney"): east, (DataCapability.MINUTE, "sina"): sina},
        DataCapability.MINUTE,
    )

    port = RoutedMinutePort(router)

    async def _call() -> tuple[list[dict[str, Any]], str | None]:
        rows = await port.get_minute_bars("600000", klt=5, count=48)
        return rows, current_source()

    rows, source = asyncio.run(_call())

    assert rows[0]["source"] == "sina"
    assert east.calls == 1 and sina.calls == 1
    assert source == "sina"


def test_overseas_fails_over_to_tencent_with_provenance() -> None:
    east = _OverseasAdapter("eastmoney", fail=True)
    tencent = _OverseasAdapter("tencent", fail=False)
    router = _router(
        {DataCapability.OVERSEAS_KLINE: ["eastmoney", "tencent"]},
        {
            (DataCapability.OVERSEAS_KLINE, "eastmoney"): east,
            (DataCapability.OVERSEAS_KLINE, "tencent"): tencent,
        },
        DataCapability.OVERSEAS_KLINE,
    )

    port = RoutedOverseasPort(router)

    async def _call() -> tuple[list[dict[str, Any]], str | None]:
        rows = await port.get_overseas_kline("100.NDX", count=60)
        return rows, current_source()

    rows, source = asyncio.run(_call())

    assert rows[0]["source"] == "tencent"
    assert source == "tencent"


def test_pool_snapshot_fails_over_to_ths() -> None:
    """东财挂了，三池整组落到同花顺（sprint 没等价源会另行失败，不拼装）。"""
    east = _PoolAdapter("eastmoney", fail=True)
    ths = _PoolAdapter("ths", fail=False)
    router = _router(
        {DataCapability.POOL_SNAPSHOT: ["eastmoney", "ths"]},
        {
            (DataCapability.POOL_SNAPSHOT, "eastmoney"): east,
            (DataCapability.POOL_SNAPSHOT, "ths"): ths,
        },
        DataCapability.POOL_SNAPSHOT,
    )

    port = RoutedSnapshotPort(router)

    async def _call() -> tuple[list[dict[str, Any]], str | None]:
        rows = await port.get_zt_pool(TRADE_DATE)
        return rows, current_source()

    rows, source = asyncio.run(_call())

    assert rows[0]["source"] == "ths"
    assert source == "ths"


class _GapSpy:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []
        self.resolves: list[dict[str, Any]] = []

    async def record(self, **kwargs: Any) -> None:
        self.records.append(kwargs)

    async def resolve(self, **kwargs: Any) -> None:
        self.resolves.append(kwargs)


def test_no_backup_task_failure_records_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """lhb 无等价源：任务失败仍要走 market_data_gap（P3 失败可见性兜底）。"""
    container = _FakeContainer(routed=True)
    container.gap_recorder = _GapSpy()  # type: ignore[attr-defined]
    captured: dict[str, Any] = {}

    class _FailingLhb:
        def __init__(self, port: Any, *args: Any, **kwargs: Any) -> None:
            captured["lhb"] = port

        async def execute(self, *args: Any, **kwargs: Any) -> Any:
            return missing("eastmoney down")

    monkeypatch.setattr(sync_runner, "SyncLhb", _FailingLhb)
    class LocalRepo:
        async def rebuild_sector_daily_local(self, start, end, *, ingested_at, apply=True):
            captured["local_range"] = (start, end)
            return {"rows": 0, "gaps": []}

        async def refresh_sector_daily_metrics(self, trade_date, *, kinds=None):
            return {}

        async def commit(self):
            pass

    monkeypatch.setattr(sync_runner, "SqlSyncRepository", lambda session: LocalRepo())

    @asynccontextmanager
    async def scope():
        yield object()

    asyncio.run(
        sync_runner.run_sync(
            container,  # type: ignore[arg-type]
            ["lhb"],
            trade_date=TRADE_DATE,
            universe=["600000"],
            session_scope=scope,
        )
    )

    assert isinstance(captured["lhb"], HealthTaggedPort)
    assert container.gap_recorder.records[0]["data_point"] == "lhb"  # type: ignore[attr-defined]
    assert container.gap_recorder.records[0]["error_type"] == "all_sources_failed"  # type: ignore[attr-defined]
