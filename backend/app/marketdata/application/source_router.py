"""能力级路由（P2.3）：按「健康 + 优先级」选源，主源失败自动漂移、恢复自动切回。

两个协作者：

- `RouteSelector`：把「目录声明 + DB 启用 + 健康状态 + 适配器是否实现该方法」折成
  有序句柄列表；只读健康快照，5 秒缓存，健康迁移/管理端改优先级时失效。
- `SourceRouter`：拿有序句柄逐个尝试，只对 `DataUnavailable`（含子类）换源；
  `SourceNotApplicable` 跳过且不记失败；成功记 `record_success`，失败记
  `record_failure` 并在状态迁移时发健康事件。

**路由器不重试**（适配器内部已有 3 次），也不做空结果的业务判断——空结果是否算失败
由目录里该能力的 `allow_empty` / `min_rows` 决定。
"""
from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from app.marketdata.domain.source_catalog import (
    SourceCatalogPort,
    capability_spec,
    effective_priority,
    source_spec,
)
from app.marketdata.domain.source_health import (
    STATUS_RANK,
    HealthTransition,
    SourceHandle,
    SourceHealthStorePort,
    failure_kind,
    note_source,
    source_scope,
)
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import (
    AllSourcesUnavailable,
    DataUnavailable,
    SourceNotApplicable,
)
from app.shared.kernel.time import now_utc

DEFAULT_ORDER_TTL_SECONDS = 5.0
DEFAULT_MIN_DWELL_SECONDS = 300.0

PortFactory = Callable[[str, DataCapability], Any | None]
TransitionHook = Callable[[HealthTransition], Awaitable[None]]


class RouteSelector:
    """把目录 + 健康折成有序句柄；带 5 秒顺序缓存与回切滞回。"""

    def __init__(
        self,
        catalog: SourceCatalogPort,
        health: SourceHealthStorePort,
        port_for: PortFactory,
        *,
        ttl_seconds: float = DEFAULT_ORDER_TTL_SECONDS,
        min_dwell_seconds: float = DEFAULT_MIN_DWELL_SECONDS,
        enabled_capabilities: set[DataCapability] | None = None,
        clock=now_utc,
    ) -> None:
        self._catalog = catalog
        self._health = health
        self._port_for = port_for
        self._ttl = max(0.0, ttl_seconds)
        self._min_dwell = max(0.0, min_dwell_seconds)
        # `None` = 全部能力都走路由；否则只有集合内的能力参与换源，
        # 其余能力退化为「只走目录里优先级最高的源」（与 P1 单源直连一致）。
        self._enabled = enabled_capabilities
        self._clock = clock
        # (capability, method) -> (expires_at_monotonic, handles)
        self._cache: dict[
            tuple[DataCapability, str | None], tuple[float, list[SourceHandle]]
        ] = {}
        # capability -> (source, priority, switched_at)
        self._switched: dict[DataCapability, tuple[str, int, datetime]] = {}

    @property
    def enabled_capabilities(self) -> list[str]:
        """参与自动换源的能力（空列表 = 未配置路由能力，全部能力都走单源直连）。"""
        if self._enabled is None:
            return []
        return sorted(cap.value for cap in self._enabled)

    # ---- 顺序
    def invalidate(self, capability: DataCapability | None = None) -> None:
        if capability is None:
            self._cache.clear()
            return
        for key in [k for k in self._cache if k[0] == capability]:
            self._cache.pop(key, None)

    async def order(
        self, capability: DataCapability, method: str | None = None
    ) -> list[SourceHandle]:
        if self._enabled is not None and capability not in self._enabled:
            # 未开启路由的能力：只给一个句柄（目录里优先级最高的可用源），
            # 路由器没有备源可换，行为与 P1 的单源直连逐字节一致。
            single = await self._single(capability, method)
            return [single] if single is not None else []

        key = (capability, method)
        cached = self._cache.get(key)
        now_mono = time.monotonic()
        if cached is not None and cached[0] > now_mono:
            return list(cached[1])

        sources = await self._catalog.source_order(capability)
        handles: list[SourceHandle] = []
        for name in sources:
            if self._health.is_cooling(name, capability):
                continue
            port = self._port_for(name, capability)
            if port is None:
                continue
            if method is not None and not hasattr(port, method):
                continue
            row = self._health.get(name, capability)
            status = (
                self._health.effective_status(row) if row is not None else "unknown"
            )
            if status in ("cooling", "disabled"):
                continue
            spec = source_spec(name)
            handles.append(
                SourceHandle(
                    name=name,
                    capability=capability,
                    # 能力级优先序优先（同一源在不同能力上主备可能相反），无则用源级。
                    priority=(
                        effective_priority(name, capability) if spec is not None else 100
                    ),
                    status=status,
                    latency_ms_ewma=row.latency_ms_ewma if row is not None else None,
                    last_ok_at=row.last_ok_at if row is not None else None,
                    port=port,
                )
            )

        handles.sort(
            key=lambda h: (
                STATUS_RANK.get(h.status, 9),
                h.priority,
                h.latency_ms_ewma if h.latency_ms_ewma is not None else 1 << 30,
                -(h.last_ok_at.timestamp() if h.last_ok_at is not None else 0.0),
            )
        )
        # 驻留的源已不在候选里（冷却/禁用/未装配）时清掉滞回，否则会永远卡在备源
        sticky = self._switched.get(capability)
        if sticky is not None and sticky[0] not in {h.name for h in handles}:
            self._switched.pop(capability, None)
        self._cache[key] = (now_mono + self._ttl, handles)
        return list(handles)

    # ---- 回切滞回
    async def preferred(
        self, capability: DataCapability, method: str | None = None
    ) -> str | None:
        """目录里优先级最高且确实实现了该方法的源（忽略健康状态）。

        用来判断「这次是不是降级到了备源」——`order()` 已经把冷却源剔掉，
        只看 `handles[0]` 会把「本来就该走备源」误当成「没切换」。
        """
        for name in await self._catalog.source_order(capability):
            port = self._port_for(name, capability)
            if port is None:
                continue
            if method is not None and not hasattr(port, method):
                continue
            return name
        return None

    async def _single(
        self, capability: DataCapability, method: str | None = None
    ) -> SourceHandle | None:
        name = await self.preferred(capability, method)
        if name is None:
            return None
        row = self._health.get(name, capability)
        spec = source_spec(name)
        return SourceHandle(
            name=name,
            capability=capability,
            priority=(
                effective_priority(name, capability) if spec is not None else 100
            ),
            status="ok",
            latency_ms_ewma=row.latency_ms_ewma if row is not None else None,
            last_ok_at=row.last_ok_at if row is not None else None,
            port=self._port_for(name, capability),
        )

    def sticky_ok(self, handle: SourceHandle) -> bool:
        """该句柄现在能不能试；回切滞回期内只许试同/更低优先级的源。"""
        entry = self._switched.get(handle.capability)
        if entry is None:
            return True
        name, priority, at = entry
        if handle.name == name:
            return True
        if (self._clock() - at).total_seconds() >= self._min_dwell:
            self._switched.pop(handle.capability, None)
            return True
        return handle.priority > priority

    def mark_switched(
        self, capability: DataCapability, source: str, priority: int, at: datetime
    ) -> None:
        self._switched[capability] = (source, priority, at)

    def is_sticky_source(self, capability: DataCapability, source: str) -> bool:
        entry = self._switched.get(capability)
        return entry is not None and entry[0] == source

    def clear_sticky(self, capability: DataCapability) -> None:
        self._switched.pop(capability, None)


class SourceRouter:
    """按能力路由一次调用；被 `Routed*Port` 包成端口对用例暴露。"""

    def __init__(
        self,
        selector: RouteSelector,
        health: SourceHealthStorePort,
        *,
        clock=now_utc,
        on_transition=None,
    ) -> None:
        self._selector = selector
        self._health = health
        self._clock = clock
        self._on_transition = on_transition

    async def call(
        self, capability: DataCapability, method: str, *args: Any, **kwargs: Any
    ) -> Any:
        handles = await self._selector.order(capability, method)
        if not handles:
            raise AllSourcesUnavailable(capability, attempts=[], last_ok_at=None)
        preferred = await self._selector.preferred(capability, method)
        errors: list[dict[str, Any]] = []
        for handle in handles:
            if not self._selector.sticky_ok(handle):
                continue
            started = time.monotonic()
            try:
                with source_scope(handle.name):
                    result = await getattr(handle.port, method)(*args, **kwargs)
                self._validate(handle, result)
            except SourceNotApplicable as exc:
                # 源不覆盖该标的/周期：跳过且**不记失败**，也不冷却
                errors.append(
                    {"source": handle.name, "error": f"{exc.code}: {exc.message}"}
                )
                continue
            except DataUnavailable as exc:
                errors.append(
                    {"source": handle.name, "error": f"{exc.code}: {exc.message}"}
                )
                transition = self._health.record_failure(
                    handle.name,
                    handle.capability,
                    failure_kind(exc),
                    at=self._clock(),
                )
                if transition is not None:
                    await self._emit(transition)
                continue
            elapsed = int((time.monotonic() - started) * 1000)
            # 与「目录里优先级最高的可用源」比对，而不是与过滤后的 handles[0] 比对：
            # 主源因冷却被剔除时 handles[0] 本来就是备源，只看它会漏记这次切换。
            switched = handle.name != preferred and not self._selector.is_sticky_source(
                capability, handle.name
            )
            transition = self._health.record_success(
                handle.name,
                handle.capability,
                elapsed,
                switched=switched,
                at=self._clock(),
            )
            if switched:
                self._selector.mark_switched(
                    capability, handle.name, handle.priority, self._clock()
                )
                self._selector.invalidate(capability)
            if transition is not None:
                await self._emit(transition)
            # P3 provenance：作用域已退出，但采集用例在返回后还要写库，
            # 把命中的源留在 contextvar 里供 `last_source()` 读取。
            note_source(handle.name)
            return result
        raise AllSourcesUnavailable(
            capability,
            attempts=errors,
            last_ok_at=max(
                (h.last_ok_at for h in handles if h.last_ok_at is not None),
                default=None,
            ),
        )

    def _validate(self, handle: SourceHandle, result: Any) -> None:
        spec = capability_spec(handle.name, handle.capability)
        if spec is None:
            return
        if result is None:
            raise DataUnavailable(f"{handle.capability} 返回空")
        if isinstance(result, (list, tuple, dict)):
            count = len(result)
            if count == 0 and not spec.allow_empty:
                raise DataUnavailable(f"{handle.capability} 返回空结果")
            if spec.min_rows is not None and count < spec.min_rows:
                raise DataUnavailable(
                    f"insufficient_rows: {count} < {spec.min_rows}"
                )

    async def _emit(self, transition: HealthTransition) -> None:
        if self._on_transition is not None:
            await self._on_transition(transition)


__all__ = [
    "DEFAULT_MIN_DWELL_SECONDS",
    "DEFAULT_ORDER_TTL_SECONDS",
    "RouteSelector",
    "SourceRouter",
]
