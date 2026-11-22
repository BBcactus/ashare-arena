"""跑全部自检探针，汇总成一份报告。

两条硬约束：

1. **探针互不影响**：一个探针抛异常只让它自己变 `fail`，其余照跑
   （`asyncio.gather(..., return_exceptions=True)`）。
2. **耗时由用例统一记**：探针只回答「现在是什么情况」，不各自 `perf_counter`，
   这样五个探针的 `latency_ms` 口径一致。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence

from app.shared.kernel.time import now_cn
from app.trading.domain.ports import SelfCheckPort
from app.trading.domain.selfcheck import CheckResult, SelfCheckReport, worst_status


def _elapsed_ms(started: float) -> int:
    return max(0, round((time.perf_counter() - started) * 1000))


class RunSelfCheck:
    """跑全部探针，汇总成一份报告。探针互不影响。"""

    def __init__(self, probes: Sequence[SelfCheckPort]) -> None:
        self._probes = tuple(probes)

    async def execute(self) -> SelfCheckReport:
        checked_at = now_cn()
        outcomes = await asyncio.gather(
            *(self._timed(probe) for probe in self._probes),
            return_exceptions=True,
        )
        checks = [
            self._result_of(probe, outcome)
            for probe, outcome in zip(self._probes, outcomes, strict=True)
        ]
        return SelfCheckReport(
            status=worst_status(check.status for check in checks),
            checked_at=checked_at,
            checks=tuple(checks),
        )

    async def _timed(self, probe: SelfCheckPort) -> tuple[CheckResult | BaseException, int]:
        started = time.perf_counter()
        try:
            result = await probe.run()
        except Exception as exc:  # noqa: BLE001 - 探针异常只降级本条，不炸整份报告
            return exc, _elapsed_ms(started)
        return result, _elapsed_ms(started)

    def _result_of(
        self,
        probe: SelfCheckPort,
        outcome: tuple[CheckResult | BaseException, int] | BaseException,
    ) -> CheckResult:
        # gather(return_exceptions=True) 只兜 BaseException（如取消）；正常路径是元组。
        if isinstance(outcome, BaseException):
            return self._failed(probe, outcome, latency_ms=None)
        result, latency_ms = outcome
        if isinstance(result, BaseException):
            return self._failed(probe, result, latency_ms=latency_ms)
        # frozen dataclass：统一用用例计时覆盖探针可能留下的值。
        return CheckResult(
            name=result.name,
            label=result.label,
            status=result.status,
            detail=result.detail,
            metrics=result.metrics,
            latency_ms=latency_ms,
        )

    def _failed(
        self,
        probe: SelfCheckPort,
        exc: BaseException,
        *,
        latency_ms: int | None,
    ) -> CheckResult:
        return CheckResult(
            name=probe.name,
            label=str(getattr(probe, "label", probe.name)),
            status="fail",
            detail=f"探针执行异常（{type(exc).__name__}）",
            latency_ms=latency_ms,
        )
