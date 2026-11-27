"""指数 / 涨跌家数适配器：把 marketdata 用例接到 agent 域的 watch 快照端口。

跨领域转换只在这层发生（与 `watch_quotes.py` 同构）：agent 领域只认
`WatchSubject`，不 import marketdata 的模型；指数取不到当日数据就**不放行**
（旧点位不能当「现在涨了 x%」），由评估器记 gap。
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Protocol

from app.agent.domain.watch import (
    BREADTH_LABEL,
    BREADTH_METRICS,
    BREADTH_TARGET,
    WatchSubject,
    WatchTargetKind,
)
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import now_cn


class _IndexSnapshotUseCase(Protocol):
    """只依赖用例的读接口，不 import marketdata 的实现类（跨域只做窄依赖）。"""

    async def execute(self) -> ToolResult: ...


class _BreadthUseCase(Protocol):
    async def execute(self, *, now: datetime | None = None) -> ToolResult: ...


class MarketWatchIndexAdapter:
    """`GetIndexSnapshot` → watch 指数快照（stale / 无价的指数直接略过）。"""

    def __init__(
        self, snapshots: _IndexSnapshotUseCase, *, clock: Callable[[], datetime] = now_cn
    ) -> None:
        self._snapshots = snapshots
        self._clock = clock

    async def get_index_snapshots(self, keys: list[str]) -> dict[str, WatchSubject]:
        wanted = set(keys)
        if not wanted:
            return {}
        result = await self._snapshots.execute()
        indexes = (result.fact or {}).get("indexes") if result.fact else None
        if not isinstance(indexes, list):
            return {}
        moment = self._clock()
        out: dict[str, WatchSubject] = {}
        for row in indexes:
            if not isinstance(row, dict):
                continue
            key = str(row.get("key") or "")
            if key not in wanted or row.get("stale"):
                continue
            price = _decimal(row.get("price"))
            if price is None or price <= 0:
                continue
            out[key] = WatchSubject(
                code=key,
                name=str(row.get("name") or key),
                kind=WatchTargetKind.INDEX,
                as_of=moment,
                price=price,
                change_pct=_decimal(row.get("change_pct")),
            )
        return out


class MarketWatchBreadthAdapter:
    """`GetMarketBreadth` → watch 广度快照（拿不到返回 None，由评估器记 gap）。"""

    def __init__(
        self, breadth: _BreadthUseCase, *, clock: Callable[[], datetime] = now_cn
    ) -> None:
        self._breadth = breadth
        self._clock = clock

    async def get_breadth(self) -> WatchSubject | None:
        result = await self._breadth.execute(now=self._clock())
        if not result.ok or not isinstance(result.fact, dict):
            return None
        counts = {
            metric: value
            for metric in BREADTH_METRICS
            if (value := _decimal(result.fact.get(metric))) is not None
        }
        if not counts:
            return None
        return WatchSubject(
            code=BREADTH_TARGET,
            name=BREADTH_LABEL,
            kind=WatchTargetKind.BREADTH,
            as_of=result.as_of or self._clock(),
            counts=counts,
        )


def _decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() else None
