"""全市场涨跌家数（市场广度）：全市场个股快照现算 + 三池家数。

口径（`docs/glossary.md`「涨跌家数」）：

- 上涨/下跌/平盘：全市场 A 股逐只涨跌幅（ratio）符号计数，停牌/无涨跌幅的不计；
- 涨停/跌停/炸板：直接数涨停池 / 跌停池 / 炸板池的只数（与情绪面板同一批池子，
  不重复实现涨跌停判定）；
- 缺数据写 `None` + gap/notes，**不当 0**。上游整批缺失（如 `ulist` 全失败）时
  仍返回三池家数，只把涨跌家数留空；全都拿不到才整体 `missing`。

为什么复用 `SectorLiveSourcePort`：它已经覆盖全市场 5576 只（板块聚合时每 300s
拉一拍），本用例不另开上游，只在自己的短缓存里复用同一份原料。评估器 30s 跑一轮，
60s 缓存把上游压力压到「最多每分钟一拍」。
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime

from app.marketdata.application.get_snapshot import GetDtPool, GetZbPool, GetZtPool
from app.marketdata.application.sector_flow_local import SectorLiveSourcePort
from app.marketdata.domain.models import FlowTick
from app.shared.kernel.errors import DomainError
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import now_cn, to_cn, trade_date_of

#: 广度快照缓存：评估器 30s 一轮，60s 内复用同一拍，避免每轮都拉 56 批全市场
DEFAULT_CACHE_SECONDS = 60.0


@dataclass(slots=True)
class GetMarketBreadth:
    """当前交易日的全市场涨跌家数快照（进程内短缓存）。"""

    source: SectorLiveSourcePort
    zt_pool: GetZtPool
    zb_pool: GetZbPool
    dt_pool: GetDtPool
    cache_seconds: float = DEFAULT_CACHE_SECONDS
    _cache: tuple[date, datetime, ToolResult] | None = field(
        default=None, init=False, repr=False
    )

    async def execute(self, *, now: datetime | None = None) -> ToolResult:
        moment = to_cn_moment(now)
        day = trade_date_of(moment)
        cached = self._cache
        if (
            cached is not None
            and cached[0] == day
            and (moment - cached[1]).total_seconds() < self.cache_seconds
        ):
            return cached[2]

        notes: list[str] = []
        advancing: int | None = None
        declining: int | None = None
        flat: int | None = None
        requested = 0
        quoted = 0
        failed_batches = 0
        try:
            reference = await self.source.load_reference(day)
            batch = await self.source.fetch_ticks(reference.codes, trade_date=day)
            requested = batch.requested
            quoted = len(batch.ticks)
            failed_batches = batch.failed_batches
            if quoted:
                adv, dec, unchanged = _count_direction(batch.ticks.items())
                advancing, declining, flat = adv, dec, unchanged
            else:
                notes.append("market_breadth.quotes_unavailable")
            if batch.failed_batches:
                notes.append(f"market_breadth.partial_coverage:{batch.failed_batches}")
        except DomainError as exc:
            notes.append(f"market_breadth.quotes_unavailable:{exc.code}")

        zt, zb, dt = await asyncio.gather(
            self.zt_pool.execute(day),
            self.zb_pool.execute(day),
            self.dt_pool.execute(day),
            return_exceptions=True,
        )
        limit_up_count, note = _pool_count(zt, "limit_up")
        _append_note(notes, note)
        broken_board_count, note = _pool_count(zb, "broken_board")
        _append_note(notes, note)
        limit_down_count, note = _pool_count(dt, "limit_down")
        _append_note(notes, note)

        fact = {
            "trade_date": day.isoformat(),
            "advancing_count": advancing,
            "declining_count": declining,
            "flat_count": flat,
            "limit_up_count": limit_up_count,
            "limit_down_count": limit_down_count,
            "broken_board_count": broken_board_count,
            "coverage": {
                "requested": requested,
                "quoted": quoted,
                "failed_batches": failed_batches,
            },
        }
        if not any(
            fact[key] is not None
            for key in (
                "advancing_count",
                "declining_count",
                "flat_count",
                "limit_up_count",
                "limit_down_count",
                "broken_board_count",
            )
        ):
            return missing(
                "market_breadth.unavailable",
                evidence="全市场逐只快照与涨停/跌停/炸板三池均未取到",
                as_of=moment,
                notes=notes,
            )

        result = ok(
            fact,
            evidence=(
                "全市场 A 股逐只涨跌幅（eastmoney ulist 分批，n/requested 见 coverage）"
                "+ 涨停/跌停/炸板三池只数；停牌/无涨跌幅不计入涨跌家数"
            ),
            as_of=moment,
            notes=notes,
        )
        self._cache = (day, moment, result)
        return result


def _count_direction(ticks: Iterable[tuple[str, FlowTick]]) -> tuple[int, int, int]:
    """按涨跌幅符号数上涨 / 下跌 / 平盘；`change_pct` 缺失的不计入任何一类。"""
    advancing = declining = flat = 0
    for _code, tick in ticks:
        if tick.change_pct is None:
            continue
        if tick.change_pct > 0:
            advancing += 1
        elif tick.change_pct < 0:
            declining += 1
        else:
            flat += 1
    return advancing, declining, flat


def _pool_count(result: object, name: str) -> tuple[int | None, str | None]:
    """池子结果 → 只数；抛异常/缺数据返回 `(None, note)`，不把缺失当 0。"""
    if isinstance(result, BaseException):
        return None, f"market_breadth.{name}_unavailable"
    tool = result
    if not isinstance(tool, ToolResult) or not tool.ok or not isinstance(tool.fact, dict):
        return None, f"market_breadth.{name}_unavailable"
    # 池子的 `count` 是权威只数（截断前统计），`stocks` 只作兜底
    count = tool.fact.get("count")
    if isinstance(count, int) and not isinstance(count, bool):
        return count, None
    stocks = tool.fact.get("stocks")
    if isinstance(stocks, list):
        return len(stocks), None
    return None, f"market_breadth.{name}_unavailable"


def _append_note(notes: list[str], note: str | None) -> None:
    if note is not None:
        notes.append(note)


def to_cn_moment(now: datetime | None) -> datetime:
    """评估时刻统一到北京时区（与 watch 评估器同一口径）。"""
    return to_cn(now) if now is not None else now_cn()
