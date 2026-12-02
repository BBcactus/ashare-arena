"""源级健康快照（P2）：健康状态 + 冷却 + 回切滞回的领域模型。

边界（设计稿 §5.1 / §5.3）：

- **内存权威**：路由器每个请求读的是进程内 `SourceHealthStore` 的快照，不查库。
- **仅状态迁移立即写**：`ok→cooling` / `cooling→ok` 这类迁移立刻 `flush` 一行，其余计数
  按 `SOURCE_HEALTH_FLUSH_SECONDS` 批量落库（写放大护栏 R4）。
- 表 `market_source_health` 只有 `SourceHealthRepository.flush()` 一个写入口，
  `status` 也只在 `SourceHealthStore.record_success/record_failure` 里改。

本模块是纯 domain（零框架依赖），内存实现与 SQL 仓储在 `marketdata/infrastructure/source_health.py`。
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal, Protocol, runtime_checkable

from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.time import now_utc

SourceStatus = Literal["ok", "degraded", "cooling", "unknown", "disabled"]

STATUSES: frozenset[str] = frozenset({"ok", "degraded", "cooling", "unknown", "disabled"})
"""全部合法状态；迁移里的 CHECK 约束与这里必须一致。"""

#: 路由排序里 ok 最优先、degraded 排最后；cooling/disabled 根本不该出现在候选里。
STATUS_RANK: dict[str, int] = {"ok": 0, "unknown": 1, "degraded": 2, "cooling": 9, "disabled": 9}

DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_COOLDOWN_SECONDS = 60.0
DEFAULT_RECOVER_SUCCESSES = 2
DEFAULT_MIN_DWELL_SECONDS = 300.0
DEFAULT_TTL_SECONDS = 900.0
DEFAULT_EWMA_ALPHA = 0.3


def failure_kind(exc: BaseException) -> str:
    """把一次失败归类成 `last_error_kind`（管理后台与探活日志按它聚合）。"""
    from app.marketdata.infrastructure.circuit import SourceCoolingDown, UpstreamBlocked
    from app.marketdata.infrastructure.ratelimit import UpstreamRateLimited

    if isinstance(exc, UpstreamRateLimited):
        return "rate_limited"
    if isinstance(exc, SourceCoolingDown):
        return "circuit_open"
    if isinstance(exc, UpstreamBlocked):
        return "blocked"
    if isinstance(exc, TimeoutError):
        return "timeout"
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        return code
    return type(exc).__name__


@dataclass(slots=True)
class SourceHealth:
    """一行 `market_source_health` 的内存镜像。

    状态机（依据 `consecutive_failures` / `consecutive_successes` 与冷却到期时间）：

    - `ok`：最近连续成功 ≥ `recover_successes`；候选里排最前。
    - `degraded`：失败 1–2 次未到阈值，仍候选但排在 ok 之后。
    - `cooling`：连续失败 ≥ `failure_threshold` 且 `cooldown_until` 未到；排除，到期转半开。
    - `unknown`：启动时 / 快照过期（`updated_at` 早于 TTL）；候选但排在 ok 之后。
    - `disabled`：目录里禁用，永不参与路由。
    """

    source: str
    capability: DataCapability
    status: SourceStatus = "unknown"
    consecutive_failures: int = 0
    consecutive_successes: int = 0
    latency_ms_ewma: int | None = None
    last_ok_at: datetime | None = None
    last_error_at: datetime | None = None
    last_error_kind: str | None = None
    cooldown_until: datetime | None = None
    last_probe_at: datetime | None = None
    last_switch_at: datetime | None = None
    switches_24h: int = 0
    detail: dict[str, Any] | None = None
    updated_at: datetime | None = None

    @property
    def key(self) -> tuple[str, DataCapability]:
        return (self.source, self.capability)


@dataclass(frozen=True, slots=True)
class HealthTransition:
    """一次状态迁移；路由器据此发 `system.source_degraded` / `system.source_recovered`。"""

    source: str
    capability: DataCapability
    from_status: str
    to_status: str
    consecutive_failures: int
    last_error_kind: str | None
    last_ok_at: datetime | None
    cooldown_until: datetime | None
    at: datetime
    trade_date: date


@dataclass(frozen=True, slots=True)
class SourceHandle:
    """路由器可尝试的一个 (源, 能力) 句柄；`port` 是适配器实例。"""

    name: str
    capability: DataCapability
    priority: int
    status: str
    latency_ms_ewma: int | None
    last_ok_at: datetime | None
    port: Any


# --------------------------------------------------------------------------- 源作用域
#: 路由器在调用适配器前 set 当前源名；P3 的 provenance 用得到（行会被标上 source）。
_SOURCE: ContextVar[str | None] = ContextVar("marketdata_source", default=None)


def current_source() -> str | None:
    """当前正在调用哪个源（不在 `source_scope` 内时为 None）。"""
    return _SOURCE.get()


@contextmanager
def source_scope(name: str | None):
    """标记「这段适配器调用打的是哪个源」。"""
    token = _SOURCE.set(name)
    try:
        yield
    finally:
        _SOURCE.reset(token)


def note_source(name: str | None) -> None:
    """记下「刚才这次成功调用用的是哪个源」。

    与 `source_scope` 的区别：作用域退出会 reset，而采集用例是在 fetch **之后**
    才写库，所以成功返回前要留下痕迹供 `current_source()` 读取（P3 provenance）。
    """
    _SOURCE.set(name)


# --------------------------------------------------------------------------- ports
@dataclass(frozen=True, slots=True)
class SourceProbeResult:
    """一次能力级探活的结果（与 `system.domain.datasource.ProbeOutcome` 结构兼容）。"""

    ok: bool
    latency_ms: int
    sample: str | None = None
    error: str | None = None


@runtime_checkable
class SourceProbePort(Protocol):
    """按 (源, 能力) 探活；实现见 `marketdata/infrastructure/probe.py`。"""

    async def probe(
        self, source: str, capability: DataCapability, timeout_ms: int
    ) -> SourceProbeResult: ...


@runtime_checkable
class SourceHealthRepositoryPort(Protocol):
    """健康快照的持久化端口；只有 `flush` 写库。"""

    async def load(self) -> list[SourceHealth]: ...

    async def flush(self, rows: list[SourceHealth]) -> int: ...


@runtime_checkable
class SourceHealthStorePort(Protocol):
    """进程内健康状态存储（路由/探活的唯一读写点）。"""

    def get(
        self, source: str, capability: DataCapability
    ) -> SourceHealth | None: ...

    def snapshot(self) -> list[SourceHealth]: ...

    def is_cooling(
        self, source: str, capability: DataCapability, *, at: datetime | None = None
    ) -> bool: ...

    def effective_status(
        self, row: SourceHealth, at: datetime | None = None
    ) -> SourceStatus: ...

    def record_success(
        self,
        source: str,
        capability: DataCapability,
        latency_ms: int | None = None,
        *,
        at: datetime | None = None,
        switched: bool = False,
        trade_date: date | None = None,
        probe_at: datetime | None = None,
    ) -> HealthTransition | None: ...

    def record_failure(
        self,
        source: str,
        capability: DataCapability,
        kind: str,
        *,
        at: datetime | None = None,
        trade_date: date | None = None,
        probe_at: datetime | None = None,
    ) -> HealthTransition | None: ...

    async def flush(self) -> int: ...


# --------------------------------------------------------------------------- 内存实现
class InMemorySourceHealthStore:
    """内存权威 + 批量 flush 的健康存储（设计稿 §5.1 / R4）。

    写放大护栏：`record_*` 只改内存并标记脏行，`flush()` 一次性 upsert 所有脏行；
    路由器只在**状态迁移**时立刻 `await flush()`，其余靠调度器每
    `SOURCE_HEALTH_FLUSH_SECONDS` 落一次。
    """

    def __init__(
        self,
        *,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        recover_successes: int = DEFAULT_RECOVER_SUCCESSES,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        ewma_alpha: float = DEFAULT_EWMA_ALPHA,
        repository: SourceHealthRepositoryPort | None = None,
        clock=now_utc,
    ) -> None:
        self._rows: dict[tuple[str, DataCapability], SourceHealth] = {}
        self._dirty: set[tuple[str, DataCapability]] = set()
        self._failure_threshold = max(1, failure_threshold)
        self._cooldown = timedelta(seconds=max(0.0, cooldown_seconds))
        self._recover_successes = max(1, recover_successes)
        self._ttl = timedelta(seconds=max(0.0, ttl_seconds))
        self._alpha = min(1.0, max(0.0, ewma_alpha))
        self._repository = repository
        self._clock = clock

    # ---- 读
    def _row(
        self, source: str, capability: DataCapability
    ) -> SourceHealth:
        key = (source, capability)
        row = self._rows.get(key)
        if row is None:
            row = SourceHealth(source=source, capability=capability, updated_at=self._clock())
            self._rows[key] = row
        return row

    def get(
        self, source: str, capability: DataCapability
    ) -> SourceHealth | None:
        return self._rows.get((source, capability))

    def snapshot(self) -> list[SourceHealth]:
        return list(self._rows.values())

    def _is_stale(self, row: SourceHealth, at: datetime) -> bool:
        if row.updated_at is None:
            return True
        return at - row.updated_at > self._ttl

    def effective_status(
        self, row: SourceHealth, at: datetime | None = None
    ) -> SourceStatus:
        """把冷却到期 / TTL 过期折算成对路由可见的状态。"""
        at = at or self._clock()
        if row.status == "disabled":
            return "disabled"
        if row.status == "cooling":
            if row.cooldown_until is not None and at >= row.cooldown_until:
                return "unknown"  # 冷却到期：转半开，仍可被尝试
            return "cooling"
        if self._is_stale(row, at):
            return "unknown"
        return row.status

    def is_cooling(
        self, source: str, capability: DataCapability, *, at: datetime | None = None
    ) -> bool:
        row = self._rows.get((source, capability))
        if row is None:
            return False
        return self.effective_status(row, at) == "cooling"

    # ---- 写（内存）
    def _touch(self, row: SourceHealth, at: datetime) -> None:
        row.updated_at = at
        self._dirty.add(row.key)

    def record_success(
        self,
        source: str,
        capability: DataCapability,
        latency_ms: int | None = None,
        *,
        at: datetime | None = None,
        switched: bool = False,
        trade_date: date | None = None,
        probe_at: datetime | None = None,
    ) -> HealthTransition | None:
        at = at or self._clock()
        row = self._row(source, capability)
        if probe_at is not None:
            row.last_probe_at = probe_at
        if row.status == "disabled":
            return None
        prev = row.status
        row.consecutive_successes += 1
        row.consecutive_failures = 0
        row.last_ok_at = at
        if latency_ms is not None:
            row.latency_ms_ewma = (
                int(latency_ms)
                if row.latency_ms_ewma is None
                else int(
                    (1 - self._alpha) * row.latency_ms_ewma + self._alpha * latency_ms
                )
            )
        if switched:
            if (
                row.last_switch_at is not None
                and at - row.last_switch_at <= timedelta(hours=24)
            ):
                row.switches_24h += 1
            else:
                row.switches_24h = 1
            row.last_switch_at = at
        if prev in ("ok", "unknown"):
            new_status: SourceStatus = "ok"
        elif row.consecutive_successes >= self._recover_successes:
            new_status = "ok"
        else:
            new_status = prev  # degraded/cooling 半开：再成功一次才回 ok
        if new_status == "ok":
            row.cooldown_until = None
        row.status = new_status
        self._touch(row, at)
        if new_status == prev:
            return None
        return self._transition(row, prev, new_status, at, trade_date)

    def record_failure(
        self,
        source: str,
        capability: DataCapability,
        kind: str,
        *,
        at: datetime | None = None,
        trade_date: date | None = None,
        probe_at: datetime | None = None,
    ) -> HealthTransition | None:
        at = at or self._clock()
        row = self._row(source, capability)
        if probe_at is not None:
            row.last_probe_at = probe_at
        if row.status == "disabled":
            return None
        prev = row.status
        row.consecutive_failures += 1
        row.consecutive_successes = 0
        row.last_error_at = at
        row.last_error_kind = kind
        if kind == "rate_limited" and row.consecutive_failures < self._failure_threshold:
            # 限速只降级不冷却；连续踩满阈值才真正冷却（设计稿 §5.4）
            new_status: SourceStatus = "degraded"
        elif row.consecutive_failures >= self._failure_threshold:
            new_status = "cooling"
            row.cooldown_until = at + self._cooldown
        else:
            new_status = "degraded"
        row.status = new_status
        self._touch(row, at)
        if new_status == prev:
            return None
        return self._transition(row, prev, new_status, at, trade_date)

    def _transition(
        self,
        row: SourceHealth,
        from_status: str,
        to_status: str,
        at: datetime,
        trade_date: date | None,
    ) -> HealthTransition:
        return HealthTransition(
            source=row.source,
            capability=row.capability,
            from_status=from_status,
            to_status=to_status,
            consecutive_failures=row.consecutive_failures,
            last_error_kind=row.last_error_kind,
            last_ok_at=row.last_ok_at,
            cooldown_until=row.cooldown_until,
            at=at,
            trade_date=trade_date or at.date(),
        )

    # ---- 载入 / 落库
    async def load(self) -> int:
        """从仓储载入现有快照（启动时一次）。"""
        if self._repository is None:
            return 0
        rows = await self._repository.load()
        for row in rows:
            self._rows[row.key] = row
        return len(rows)

    def sync_catalog(
        self, entries: list[tuple[str, DataCapability, bool]]
    ) -> None:
        """按目录对齐：禁用行置 `disabled`，新启用的行从 `unknown` 起。"""
        at = self._clock()
        catalog_keys: set[tuple[str, DataCapability]] = set()
        for source, capability, enabled in entries:
            key = (source, capability)
            catalog_keys.add(key)
            row = self._row(source, capability)
            if not enabled and row.status != "disabled":
                row.status = "disabled"
                row.consecutive_failures = 0
                row.cooldown_until = None
                self._touch(row, at)
            elif enabled and row.status == "disabled":
                row.status = "unknown"
                row.consecutive_failures = 0
                row.cooldown_until = None
                self._touch(row, at)
        # 目录里已不存在的行也置 disabled（保留历史，不删）
        for key, row in self._rows.items():
            if key not in catalog_keys and row.status != "disabled":
                row.status = "disabled"
                row.consecutive_failures = 0
                row.cooldown_until = None
                self._touch(row, at)

    async def flush(self) -> int:
        """把所有脏行一次性 upsert 回库；返回写入行数。"""
        if self._repository is None or not self._dirty:
            return 0
        rows = [self._rows[key] for key in self._dirty if key in self._rows]
        self._dirty.clear()
        if not rows:
            return 0
        return await self._repository.flush(rows)


__all__ = [
    "DEFAULT_COOLDOWN_SECONDS",
    "DEFAULT_MIN_DWELL_SECONDS",
    "DEFAULT_RECOVER_SUCCESSES",
    "DEFAULT_TTL_SECONDS",
    "STATUSES",
    "STATUS_RANK",
    "HealthTransition",
    "InMemorySourceHealthStore",
    "SourceHandle",
    "SourceHealth",
    "SourceHealthRepositoryPort",
    "SourceHealthStorePort",
    "SourceProbePort",
    "SourceProbeResult",
    "SourceStatus",
    "current_source",
    "failure_kind",
    "source_scope",
]
