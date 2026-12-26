"""能力级路由端口（P2.3）：把 `SourceRouter` 包成 domain 里的端口形状。

容器在 `SOURCE_ROUTING_MODE=routed` 时用这些端口替换 P1 的固定顺序降级；
`legacy` 模式继续用 `LegacyQuoteFailover` / `LegacyKlineFailover`（行为不变）。
"""
from __future__ import annotations

import time
from datetime import date
from typing import Any

from app.marketdata.application.source_router import SourceRouter
from app.marketdata.domain.source_health import failure_kind
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import DataUnavailable, SourceNotApplicable


class RoutedQuotePort:
    """行情：`QUOTE` 能力，主源失败自动漂移到下一个健康源。"""

    def __init__(self, router: SourceRouter) -> None:
        self._router = router

    async def get_quote(self, code: str) -> Any:
        return await self._router.call(DataCapability.QUOTE, "get_quote", code)

    async def get_quotes(self, codes: list[str]) -> dict[str, Any]:
        return await self._router.call(DataCapability.QUOTE, "get_quotes", codes)


class RoutedKlinePort:
    """K 线：个股 / 指数 / 指数全量 / 日线归档各走自己的能力。"""

    def __init__(self, router: SourceRouter) -> None:
        self._router = router

    async def get_kline_daily(
        self, code: str, count: int = 120, adjust: str = "qfq", *, period: str = "1d"
    ) -> list[Any]:
        return await self._router.call(
            DataCapability.KLINE_STOCK,
            "get_kline_daily",
            code,
            count,
            adjust,
            period=period,
        )

    async def get_index_kline(
        self, index: str, count: int = 120, adjust: str = "none", *, period: str = "1d"
    ) -> list[Any]:
        return await self._router.call(
            DataCapability.KLINE_INDEX,
            "get_index_kline",
            index,
            count,
            adjust,
            period=period,
        )

    async def get_index_kline_all(
        self, index: str, *, adjust: str = "none"
    ) -> list[Any]:
        return await self._router.call(
            DataCapability.KLINE_INDEX_ALL,
            "get_index_kline_all",
            index,
            adjust=adjust,
        )

    async def get_daily_kline(
        self, code: str, beg: date, end: date
    ) -> list[Any]:
        return await self._router.call(
            DataCapability.DAILY_KLINE, "get_daily_kline", code, beg, end
        )


class RoutedMinutePort:
    """分钟 K 线：`MINUTE` 能力（东财 → 新浪；新浪只支持 1/5 分钟）。"""

    def __init__(self, router: SourceRouter) -> None:
        self._router = router

    async def get_minute_bars(
        self, code: str, *, klt: int = 5, count: int = 240
    ) -> list[Any]:
        return await self._router.call(
            DataCapability.MINUTE, "get_minute_bars", code, klt=klt, count=count
        )


class RoutedOverseasPort:
    """外盘指数日线：`OVERSEAS_KLINE` 能力（东财 → 腾讯，腾讯只覆盖美/港 5 指数）。"""

    def __init__(self, router: SourceRouter) -> None:
        self._router = router

    async def get_overseas_kline(self, secid: str, *, count: int = 520) -> list[Any]:
        return await self._router.call(
            DataCapability.OVERSEAS_KLINE, "get_overseas_kline", secid, count=count
        )


class RoutedSnapshotPort:
    """快照：池子 / 龙虎榜 / 板块资金流 / 成分股按能力路由。"""

    def __init__(self, router: SourceRouter) -> None:
        self._router = router

    async def get_zt_pool(self, trade_date: date) -> list[Any]:
        return await self._router.call(
            DataCapability.POOL_SNAPSHOT, "get_zt_pool", trade_date
        )

    async def get_zb_pool(self, trade_date: date) -> list[Any]:
        return await self._router.call(
            DataCapability.POOL_SNAPSHOT, "get_zb_pool", trade_date
        )

    async def get_dt_pool(self, trade_date: date) -> list[Any]:
        return await self._router.call(
            DataCapability.POOL_SNAPSHOT, "get_dt_pool", trade_date
        )

    async def get_sprint_pool(self, trade_date: date | None = None) -> list[Any]:
        return await self._router.call(
            DataCapability.POOL_SNAPSHOT, "get_sprint_pool", trade_date
        )

    async def get_dragon_tiger(self, trade_date: date) -> list[Any]:
        return await self._router.call(
            DataCapability.LHB, "get_dragon_tiger", trade_date
        )

    async def get_lhb_detail(self, trade_date: date) -> list[Any]:
        return await self._router.call(
            DataCapability.LHB, "get_lhb_detail", trade_date
        )

    async def get_sector_flow(self, kind: str = "industry") -> list[Any]:
        return await self._router.call(
            DataCapability.SECTOR_LIST, "get_sector_flow", kind
        )

    async def get_sector_members(self, sector_code: str) -> list[Any]:
        return await self._router.call(
            DataCapability.SECTOR_MEMBERS, "get_sector_members", sector_code
        )

    async def get_sector_flow_history(
        self, sector_code: str, days: int = 90
    ) -> list[Any]:
        return await self._router.call(
            DataCapability.SECTOR_FLOW, "get_sector_flow_history", sector_code, days
        )


class RoutedIndexQuotePort:
    """指数实时报价：`INDEX_QUOTE` 能力，东财失败切腾讯（腾讯只覆盖 6 个指数）。"""

    def __init__(self, router: SourceRouter) -> None:
        self._router = router

    async def get_index_quotes(self, secids: list[str]) -> dict[str, Any]:
        return await self._router.call(
            DataCapability.INDEX_QUOTE, "get_index_quotes", secids
        )

    async def fetch_index_quotes(self, secids: list[str]) -> dict[str, Any]:
        return await self._router.call(
            DataCapability.INDEX_QUOTE, "fetch_index_quotes", secids
        )


class RoutedSectorFlowPort:
    """板块资金流：`SECTOR_FLOW` 能力（东财 → 新浪兜底）。"""

    def __init__(self, router: SourceRouter) -> None:
        self._router = router

    async def get_sector_flow(self, kind: str = "industry") -> list[Any]:
        return await self._router.call(
            DataCapability.SECTOR_FLOW, "get_sector_flow", kind
        )

    async def get_sector_flow_history(
        self, sector_code: str, days: int = 90
    ) -> list[Any]:
        return await self._router.call(
            DataCapability.SECTOR_FLOW, "get_sector_flow_history", sector_code, days
        )


class RoutedAuctionPort:
    """竞价快照：`AUCTION` 能力（当前只有东财声明）。"""

    def __init__(self, router: SourceRouter) -> None:
        self._router = router

    async def fetch_auction(self) -> list[Any]:
        return await self._router.call(DataCapability.AUCTION, "fetch_auction")

    async def fetch_auction_batch(self) -> Any:
        """带完整性元数据的竞价批次（`AuctionFetch`，见 domain models）。

        采集链路走这条；路由换源时元数据跟着所选源走，不在端口层丢失。
        """
        return await self._router.call(DataCapability.AUCTION, "fetch_auction_batch")


class RoutedAuctionProcessPort:
    """竞价过程帧：`AUCTION_PROCESS` 能力（新浪主源 → 腾讯备源）。

    `codes=None` 表示全市场一帧；`SourceRouter.call` 只在 `DataUnavailable` 时换源，
    与新浪/腾讯两个适配器的失败语义一致。
    """

    def __init__(self, router: SourceRouter) -> None:
        self._router = router

    async def fetch_auction_process(self, codes: list[str] | None = None) -> list[Any]:
        return await self._router.call(
            DataCapability.AUCTION_PROCESS, "fetch_auction_process", codes
        )


class RoutedDailySnapshotPort:
    """当日全市场日线快照：`DAILY_SNAPSHOT` 能力。"""

    def __init__(self, router: SourceRouter) -> None:
        self._router = router

    async def get_daily_snapshot(self, trade_date: date) -> Any:
        return await self._router.call(
            DataCapability.DAILY_SNAPSHOT, "get_daily_snapshot", trade_date
        )


class RoutedNewsSource:
    """单个资讯源的健康感知代理（`true fanout`，不能走 `SourceRouter.call`）。

    资讯是 `fanout` 能力：`CollectNews` 并发拉**所有**源再合并，不是「取第一个成功的源」，
    所以不能复用一个 `SourceRouter.call`。这里只做两件事：
    1. 冷却中的源直接抛 `SourceNotApplicable`——`CollectNews._fetch` 会把它记成 gap，
       不会拖垮其余源；
    2. 每次调用回写健康（成功/失败都记），让探活之外的真实流量也能喂状态机。
    """

    def __init__(self, name: str, port: Any, health: Any, *, clock: Any = None) -> None:
        self._name = name
        self._port = port
        self._health = health
        self._clock = clock or time.monotonic

    async def fetch_latest(self, *, limit: int = 50) -> Any:
        capability = DataCapability.NEWS
        if self._health.is_cooling(self._name, capability):
            raise SourceNotApplicable(
                f"{self._name} 的资讯能力冷却中，本轮跳过",
                detail={"source": self._name, "capability": capability.value},
            )
        started = self._clock()
        try:
            items = await self._port.fetch_latest(limit=limit)
        except DataUnavailable as exc:
            self._health.record_failure(self._name, capability, failure_kind(exc))
            raise
        self._health.record_success(
            self._name, capability, int((self._clock() - started) * 1000)
        )
        return items


__all__ = [
    "RoutedAuctionPort",
    "RoutedAuctionProcessPort",
    "RoutedDailySnapshotPort",
    "RoutedKlinePort",
    "RoutedMinutePort",
    "RoutedNewsSource",
    "RoutedOverseasPort",
    "RoutedQuotePort",
    "RoutedSectorFlowPort",
    "RoutedSnapshotPort",
]
