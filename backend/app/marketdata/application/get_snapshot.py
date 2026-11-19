"""快照类读用例：涨停池 / 龙虎榜 / 板块资金流。

时点规则由 `trading_dates.resolve_trade_date` 统一处理：
- 涨停池 15:05 后才最终，盘中拿到的可能是「截至当前」快照；
- 龙虎榜 16:00 后才公布当日，盘前/盘中默认看上一交易日。
"""
from __future__ import annotations

from datetime import date, datetime

from app.marketdata.application.trading_dates import resolve_trade_date
from app.marketdata.domain.ports import MarketSnapshotPort, TradingCalendarPort
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import DRAGON_TIGER_READY, ZT_POOL_READY, now_cn, snapshot_as_of


class GetZtPool:
    def __init__(
        self,
        port: MarketSnapshotPort,
        calendar: TradingCalendarPort | None = None,
    ) -> None:
        self._port = port
        self._calendar = calendar

    async def execute(
        self, trade_date: date | None = None, *, now: datetime | None = None
    ) -> ToolResult:
        resolved = await resolve_trade_date(
            self._calendar,
            ready_at=ZT_POOL_READY,
            label="涨停池",
            explicit=trade_date,
            now=now,
        )
        as_of = snapshot_as_of(resolved.trade_date, ZT_POOL_READY, now=now)
        try:
            stocks = await self._port.get_zt_pool(resolved.trade_date)
        except DataUnavailable as exc:
            return missing(
                str(exc), evidence="东财 push2ex getTopicZTPool", as_of=as_of
            )
        if not stocks:
            return missing(
                f"{resolved.trade_date} 涨停池为空（非交易日 / 数据源未返回）",
                evidence="东财 push2ex getTopicZTPool",
                as_of=as_of,
            )
        return ok(
            {
                "trade_date": resolved.trade_date.isoformat(),
                "is_final": resolved.is_final,
                "count": len(stocks),
                "stocks": [stock.to_payload() for stock in stocks],
                "notes": list(resolved.notes),
            },
            evidence="东财 push2ex getTopicZTPool（价格 p 字段 ÷1000，连板数 lbc）",
            as_of=as_of,
        )


class GetDragonTiger:
    def __init__(
        self,
        port: MarketSnapshotPort,
        calendar: TradingCalendarPort | None = None,
    ) -> None:
        self._port = port
        self._calendar = calendar

    async def execute(
        self, trade_date: date | None = None, *, now: datetime | None = None
    ) -> ToolResult:
        resolved = await resolve_trade_date(
            self._calendar,
            ready_at=DRAGON_TIGER_READY,
            label="龙虎榜",
            explicit=trade_date,
            now=now,
        )
        try:
            rows = await self._port.get_dragon_tiger(resolved.trade_date)
        except DataUnavailable as exc:
            return missing(str(exc), evidence="东财 datacenter 龙虎榜")
        if not rows:
            return missing(
                f"{resolved.trade_date} 龙虎榜为空（16:00 前未公布 / 当日无上榜）",
                evidence="东财 datacenter 龙虎榜",
            )
        return ok(
            {
                "trade_date": resolved.trade_date.isoformat(),
                "count": len(rows),
                "rows": [row.to_payload() for row in rows],
                "notes": list(resolved.notes),
            },
            evidence="东财 datacenter 龙虎榜（16:00 后公布当日数据）",
            as_of=snapshot_as_of(resolved.trade_date, DRAGON_TIGER_READY, now=now),
        )


class GetSectorFlow:
    def __init__(self, port: MarketSnapshotPort) -> None:
        self._port = port

    async def execute(self) -> ToolResult:
        try:
            flows = await self._port.get_sector_flow()
        except DataUnavailable as exc:
            return missing(str(exc), evidence="东财 push2 clist/get 板块资金流")
        if not flows:
            return missing("板块资金流为空", evidence="东财 push2 clist/get 板块资金流")
        as_of = max((flow.as_of for flow in flows if flow.as_of), default=now_cn())
        return ok(
            {"count": len(flows), "sectors": [flow.to_payload() for flow in flows]},
            evidence="东财 push2 clist/get f62 主力净流入",
            as_of=as_of,
        )
