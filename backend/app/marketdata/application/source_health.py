"""能力级探活用例（P2.2）：`(源, 能力)` 维度跑一轮健康检查。

输入是 DB 里的源目录（`SourceCatalogPort.sources()` 给 enabled 标记），只探
「DB 启用且代码目录声明」的 `(source, capability)`；探活结果写回
`SourceHealthStore`，状态迁移由 store 负责，本用例只做调度与汇总。

探活频率按 `probe_tier` 分档（设计稿 §5.2）：`critical` 每 tick、`standard` 每 5
tick、`slow` 每 15 tick。一个 tick 就是一次 `execute()`（调度器
`source-health` 间隔 `SOURCE_PROBE_INTERVAL_SECONDS` 调一次）。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime

from app.marketdata.domain.source_catalog import (
    SourceCatalogPort,
    capability_spec,
)
from app.marketdata.domain.source_health import (
    SourceHealthStorePort,
    SourceProbePort,
)
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.time import now_utc

PROBE_TIER_EVERY: dict[str, int] = {"critical": 1, "standard": 5, "slow": 15}


@dataclass(frozen=True, slots=True)
class ProbeReport:
    """一轮探活的汇总，调度器任务历史与日志按它落明细。"""

    probed: int
    ok: int
    failed: int
    skipped: int
    as_of: datetime
    tick: int
    failures: list[dict[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "probed": self.probed,
            "ok": self.ok,
            "failed": self.failed,
            "skipped": self.skipped,
            "tick": self.tick,
            "as_of": self.as_of.isoformat(),
            "failures": self.failures,
        }


def _error_kind(error: str | None) -> str:
    """把探活错误串归成 `last_error_kind`（与 `failure_kind` 的取值域一致）。"""
    if not error:
        return "probe_failed"
    if "超时" in error:
        return "timeout"
    head = error.split(":", 1)[0].strip()
    if head and head.replace("_", "").isalnum() and head.islower():
        return head
    return "probe_failed"


class ProbeSourceHealth:
    def __init__(
        self,
        catalog: SourceCatalogPort,
        prober: SourceProbePort,
        health: SourceHealthStorePort,
        *,
        timeout_ms: int = 5000,
        concurrency: int = 3,
        clock=now_utc,
    ) -> None:
        self._catalog = catalog
        self._prober = prober
        self._health = health
        self._timeout_ms = max(1, int(timeout_ms))
        self._concurrency = max(1, int(concurrency))
        self._clock = clock
        self._tick = 0

    def _due(self, tier: str, *, force: bool) -> bool:
        if force:
            return True
        every = PROBE_TIER_EVERY.get(tier, PROBE_TIER_EVERY["standard"])
        return self._tick % every == 0

    async def _probe_one(
        self,
        source: str,
        capability: DataCapability,
        semaphore: asyncio.Semaphore,
        trade_date: date | None,
    ) -> tuple[bool, str | None]:
        async with semaphore:
            return await self._run(source, capability, trade_date)

    async def _run(
        self, source: str, capability: DataCapability, trade_date: date | None
    ) -> tuple[bool, str | None]:
        result = await self._prober.probe(source, capability, self._timeout_ms)
        at = self._clock()
        if result.ok:
            self._health.record_success(
                source,
                capability,
                result.latency_ms,
                at=at,
                trade_date=trade_date,
                probe_at=at,
            )
            return True, None
        kind = _error_kind(result.error)
        self._health.record_failure(
            source, capability, kind, at=at, trade_date=trade_date, probe_at=at
        )
        return False, result.error

    async def execute(
        self, *, force: bool = False, trade_date: date | None = None
    ) -> ProbeReport:
        self._tick += 1
        views = await self._catalog.sources()
        targets: list[tuple[str, DataCapability]] = []
        skipped = 0
        for view in views:
            if not view.enabled:
                continue
            for cap_view in view.capabilities:
                if not cap_view.enabled:
                    continue
                spec = capability_spec(view.name, cap_view.capability)
                if spec is None:
                    skipped += 1
                    continue
                if not self._due(spec.probe_tier, force=force):
                    continue
                targets.append((view.name, cap_view.capability))

        semaphore = asyncio.Semaphore(self._concurrency)
        results = await asyncio.gather(
            *(
                self._probe_one(source, capability, semaphore, trade_date)
                for source, capability in targets
            )
        )
        failures = [
            {"source": source, "capability": str(capability), "error": error or ""}
            for (source, capability), (ok, error) in zip(
                targets, results, strict=False
            )
            if not ok
        ]
        ok_count = sum(1 for ok, _ in results if ok)
        report = ProbeReport(
            probed=len(targets),
            ok=ok_count,
            failed=len(failures),
            skipped=skipped,
            as_of=self._clock(),
            tick=self._tick,
            failures=failures,
        )
        # 整 tick 的结果由调度器任务历史记一行；这里只负责把健康快照落库。
        await self._health.flush()
        return report


__all__ = ["PROBE_TIER_EVERY", "ProbeReport", "ProbeSourceHealth"]
