"""marketdata 落库用例：把读接口拿到的快照/榜单写进本地表。

设计口径：
- 用例只依赖 `MarketSnapshotPort` / `KlinePort`（取数）与 `SyncRepository`（落库），
  不知道 SQL、不知道调度器；
- 每个用例返回 `ToolResult`，`fact` 里是写入行数与事实日期，便于采集任务记审计与重跑；
- 采集不到就返回 `missing`（写 gap），绝不写 0 冒充数据。
"""
from __future__ import annotations

from datetime import date

from app.marketdata.domain.models import (
    DtStock,
    LhbDetail,
    SectorFlow,
    ZbStock,
    ZtStock,
)
from app.marketdata.domain.ports import KlinePort, MarketSnapshotPort, SyncRepository
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import now_cn, now_utc, trade_date_of

POOL_KINDS = ("zt", "zb", "dt")


class SyncPools:
    """同步涨停 / 炸板 / 跌停池（按 `(code, trade_date)` 幂等 upsert）。"""

    def __init__(self, port: MarketSnapshotPort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(self, kinds: tuple[str, ...] = POOL_KINDS, *, trade_date: date | None = None) -> ToolResult:
        target = trade_date or trade_date_of(now_cn())
        unknown = [kind for kind in kinds if kind not in POOL_KINDS]
        if unknown:
            return missing(f"未知的池子类型：{unknown}，只支持 {list(POOL_KINDS)}")
        ingested_at = now_utc()
        written: dict[str, int] = {}
        gaps: list[str] = []
        for kind in kinds:
            try:
                stocks = await self._fetch(kind, target)
            except DataUnavailable as exc:
                gaps.append(f"{kind}: {exc}")
                continue
            if not stocks:
                gaps.append(f"{kind}: 空池（非交易日或数据未就绪）")
                continue
            written[kind] = await self._repo.upsert_pools(
                kind, target, stocks, ingested_at=ingested_at
            )
        if not written:
            return missing("；".join(gaps) or "无数据", as_of=ingested_at)
        await self._repo.commit()
        return ok(
            {"trade_date": target.isoformat(), "written": written, "gaps": gaps},
            evidence="东财 push2ex getTopic{ZT,ZB,DT}Pool",
            as_of=ingested_at,
        )

    async def _fetch(self, kind: str, trade_date: date) -> list[ZtStock | ZbStock | DtStock]:
        if kind == "zt":
            return await self._port.get_zt_pool(trade_date)  # type: ignore[attr-defined]
        if kind == "zb":
            return await self._port.get_zb_pool(trade_date)  # type: ignore[attr-defined]
        return await self._port.get_dt_pool(trade_date)  # type: ignore[attr-defined]


class SyncSectorDaily:
    """同步板块当日资金流/水位（行业与概念各一遍）。"""

    def __init__(self, port: MarketSnapshotPort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(self, kinds: tuple[str, ...] = ("industry", "concept"), *, trade_date: date | None = None) -> ToolResult:
        target = trade_date or trade_date_of(now_cn())
        ingested_at = now_utc()
        written: dict[str, int] = {}
        gaps: list[str] = []
        for kind in kinds:
            try:
                flows: list[SectorFlow] = await self._port.get_sector_flow(kind)
            except DataUnavailable as exc:
                gaps.append(f"{kind}: {exc}")
                continue
            count = await self._repo.upsert_sector_daily(
                target, kind, flows, ingested_at=ingested_at
            )
            written[kind] = count
        if not written:
            return missing("；".join(gaps) or "无数据", as_of=ingested_at)
        await self._repo.commit()
        return ok(
            {"trade_date": target.isoformat(), "written": written, "gaps": gaps},
            evidence="东财 push2 clist/get 板块资金流",
            as_of=ingested_at,
        )


class SyncIndexKline:
    """同步指数日线（默认全历史，20000 根上限内一次拉完）。"""

    def __init__(self, port: KlinePort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(self, index: str, *, count: int = 20000) -> ToolResult:
        key = index.strip().lower()
        ingested_at = now_utc()
        try:
            if hasattr(self._port, "get_index_kline_all"):
                bars = await self._port.get_index_kline_all(key, adjust="none")  # type: ignore[attr-defined]
            else:
                bars = await self._port.get_index_kline(key, count=count, adjust="none", period="1d")
        except DataUnavailable as exc:
            return missing(str(exc), evidence=f"东财 push2his kline/get（指数 {key}）")
        if not bars:
            return missing(f"{key} 无日线数据", as_of=ingested_at)
        written = await self._repo.upsert_index_kline(key, bars, ingested_at=ingested_at)
        await self._repo.commit()
        return ok(
            {
                "index": key,
                "written": written,
                "start": bars[0].trade_date.isoformat(),
                "end": bars[-1].trade_date.isoformat(),
            },
            evidence=f"东财 push2his kline/get（指数 {key}）",
            as_of=ingested_at,
        )


class SyncLhb:
    """同步龙虎榜（榜单 + 买卖五席位），按日先删后插。"""

    def __init__(self, port: MarketSnapshotPort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(self, *, trade_date: date | None = None) -> ToolResult:
        target = trade_date or trade_date_of(now_cn())
        ingested_at = now_utc()
        try:
            details: list[LhbDetail] = await self._port.get_lhb_detail(target)
        except DataUnavailable as exc:
            return missing(str(exc), evidence="东财 datacenter RPT_DAILYBILLBOARD_DETAILSNEW")
        if not details:
            return missing(f"{target} 无龙虎榜数据（16:00 后才公布）", as_of=ingested_at)
        records, seats = await self._repo.replace_lhb(
            target, details, ingested_at=ingested_at
        )
        await self._repo.commit()
        return ok(
            {"trade_date": target.isoformat(), "records": records, "seats": seats},
            evidence="东财 datacenter 龙虎榜 3 报表",
            as_of=ingested_at,
        )
