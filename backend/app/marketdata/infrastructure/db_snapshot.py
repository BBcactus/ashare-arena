"""盘后读库适配器：盘面数据在「锁定时刻」之后一律从本地库读，不再打上游。

为什么要这样（见 `docs/time-semantics.md`）：
- 涨停池 15:05 后才最终、龙虎榜 16:00 后才公布，盘后上游返回的就是当日终值，反复请求只会
  被限流，还拿不到更多信息；
- 日线在收盘后补一次就是终值，盘中拉到的「当天那根」是当时的价，不能当收盘价用。

适配器实现与实时源相同的端口方法（返回同样的 domain 对象），所以用例层完全不用改。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime, time
from decimal import Decimal

from sqlalchemy import func, select

from app.marketdata.domain.models import (
    DragonTiger,
    DtStock,
    Kline,
    LhbDetail,
    LhbSeat,
    Quote,
    SectorFlow,
    SprintStock,
    ZbStock,
    ZtStock,
)
from app.marketdata.infrastructure.models import (
    DtPool,
    IndexKline,
    KlineDaily,
    LhbRecord,
    SectorDaily,
    SectorFlowDaily,
    SprintPool,
    ZbPool,
    ZtPool,
)
from app.marketdata.infrastructure.models import (
    LhbSeat as LhbSeatRow,
)
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import (
    CN_TZ,
    DRAGON_TIGER_READY,
    ZT_POOL_READY,
    combine_cn,
    is_locked,
    now_cn,
)

logger = logging.getLogger(__name__)

PoolScope = Callable[[], AbstractAsyncContextManager[object]]

# 盘后「数据已定格」的时刻：三池 15:05、日线 15:30（收盘集合竞价后留 30 分钟余量）、龙虎榜 16:00
KLINE_READY = time(15, 30)


def _cn_at(day: date, at: time) -> datetime:
    return combine_cn(day, at)


def _seal_time(day: date, value) -> datetime | None:
    """库里首封/末封时间存的是 timestamptz（也兼容 time），统一还原成带时区 datetime。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=CN_TZ)
    return combine_cn(day, value)


class DbSnapshotAdapter:
    """`MarketSnapshotPort` 的库读实现（只读，不写库）。"""

    def __init__(self, repo_scope: PoolScope) -> None:
        self._scope = repo_scope

    async def _session(self):
        return self._scope()

    async def _pool(self, table, trade_date: date) -> list:
        async with self._scope() as session:
            rows = (
                await session.execute(
                    select(table)
                    .where(table.trade_date == trade_date)
                    .order_by(table.limit_days.desc().nullslast(), table.code)
                )
            ).scalars().all()
        return rows

    async def get_zt_pool(self, trade_date: date | None = None) -> list[ZtStock]:
        if trade_date is None:
            raise DataUnavailable("读库需要显式交易日")
        rows = await self._pool(ZtPool, trade_date)
        if not rows:
            raise DataUnavailable(f"本地库没有 {trade_date} 涨停池（先跑 sync_marketdata --what pools）")
        return [
            ZtStock(
                code=row.code,
                name=row.name or row.code,
                first_limit_time=_seal_time(trade_date, row.first_limit_time),
                last_limit_time=_seal_time(trade_date, row.last_limit_time),
                break_count=row.break_count or 0,
                seal_amount=row.seal_amount or Decimal(0),
                turnover_pct=row.turnover_pct or Decimal(0),
                limit_days=row.limit_days or 0,
                as_of=_cn_at(trade_date, ZT_POOL_READY),
                ingested_at=row.ingested_at,
                source="db",
                price=row.price,
                change_pct=row.change_pct,
                sector=row.sector,
                board_count=row.limit_days,
                zt_stat=row.zt_stat,
                seal_ratio=row.seal_ratio,
                float_cap=row.float_cap,
                amount=row.amount,
            )
            for row in rows
        ]

    async def get_zb_pool(self, trade_date: date | None = None) -> list[ZbStock]:
        if trade_date is None:
            raise DataUnavailable("读库需要显式交易日")
        rows = await self._pool(ZbPool, trade_date)
        if not rows:
            raise DataUnavailable(f"本地库没有 {trade_date} 炸板池")
        return [
            ZbStock(
                code=row.code,
                name=row.name or row.code,
                first_limit_time=_seal_time(trade_date, row.first_limit_time),
                break_count=row.break_count or 0,
                turnover_pct=row.turnover_pct or Decimal(0),
                price=row.price,
                change_pct=row.change_pct,
                sector=row.sector,
                amount=row.amount,
                as_of=_cn_at(trade_date, ZT_POOL_READY),
                ingested_at=row.ingested_at,
                source="db",
            )
            for row in rows
        ]

    async def get_dt_pool(self, trade_date: date | None = None) -> list[DtStock]:
        if trade_date is None:
            raise DataUnavailable("读库需要显式交易日")
        rows = await self._pool(DtPool, trade_date)
        if not rows:
            raise DataUnavailable(f"本地库没有 {trade_date} 跌停池")
        return [
            DtStock(
                code=row.code,
                name=row.name or row.code,
                price=row.price,
                change_pct=row.change_pct,
                days=row.limit_days or 0,
                turnover_pct=row.turnover_pct or Decimal(0),
                sector=row.sector,
                as_of=_cn_at(trade_date, ZT_POOL_READY),
                ingested_at=row.ingested_at,
                source="db",
            )
            for row in rows
        ]

    async def get_sprint_pool(self, trade_date: date | None = None) -> list[SprintStock]:
        """强势股池定格行（15:05 由 `sprint-pool` 任务写入）；库里没有就抛 `DataUnavailable`。

        不复用 `_pool()`：强势股池没有连板/封板字段，排序按涨跌幅降序。
        """
        if trade_date is None:
            raise DataUnavailable("读库需要显式交易日")
        async with self._scope() as session:
            rows = (
                await session.execute(
                    select(SprintPool)
                    .where(SprintPool.trade_date == trade_date)
                    .order_by(SprintPool.change_pct.desc().nullslast(), SprintPool.code)
                )
            ).scalars().all()
        if not rows:
            raise DataUnavailable(f"本地库没有 {trade_date} 强势股池")
        return [
            SprintStock(
                code=row.code,
                name=row.name or row.code,
                price=row.price,
                change_pct=row.change_pct,
                turnover_pct=row.turnover_pct,
                sector=row.sector,
                as_of=_cn_at(trade_date, ZT_POOL_READY),
                ingested_at=row.ingested_at,
                source="db",
            )
            for row in rows
        ]

    async def get_lhb_detail(self, trade_date: date | None = None, *, ready_at: time | None = None) -> list[LhbDetail]:
        if trade_date is None:
            raise DataUnavailable("读库需要显式交易日")
        async with self._scope() as session:
            records = (
                await session.execute(select(LhbRecord).where(LhbRecord.trade_date == trade_date))
            ).scalars().all()
            seats = (
                await session.execute(select(LhbSeatRow).where(LhbSeatRow.trade_date == trade_date))
            ).scalars().all()
        if not records:
            raise DataUnavailable(f"本地库没有 {trade_date} 龙虎榜（16:00 后跑 sync_marketdata --what lhb）")
        # 同一天同一只票可能有多条上榜记录（不同 TRADE_ID），席位必须按 trade_id 归组，
        # 否则「买一/卖一」与机构/北向合计会把另一条榜单的席位混进来。
        by_trade: dict[tuple[str, str], dict[str, list[LhbSeat]]] = {}
        for seat in seats:
            bucket = by_trade.setdefault((seat.code, seat.trade_id or ""), {"buy": [], "sell": []})
            bucket.setdefault(seat.side, []).append(
                LhbSeat(
                    name=seat.seat_name,
                    side=seat.side,
                    buy=seat.buy,
                    sell=seat.sell,
                    net=seat.net,
                    seat_type=seat.seat_type,
                    seat_code=seat.seat_code,
                    total_buy_rio=seat.total_buy_rio,
                    rise_prob_3d=seat.rise_prob_3d,
                )
            )
        return [
            LhbDetail(
                code=record.code,
                name=record.name or record.code,
                trade_date=trade_date,
                close_price=record.close_price,
                change_pct=record.change_pct,
                turnover_rate=record.turnover_rate,
                accum_amount=record.accum_amount,
                net_buy=record.net_buy,
                buy_inst=record.buy_inst,
                sell_inst=record.sell_inst,
                reason=record.reason or "",
                as_of=_cn_at(trade_date, time(16, 0)),
                ingested_at=record.ingested_at,
                source="db",
                trade_id=record.trade_id,
                trade_market=record.trade_market,
                buy_amt=record.buy_amt or 0,
                sell_amt=record.sell_amt or 0,
                is_primary=bool(record.is_primary),
                seats_buy=tuple(by_trade.get((record.code, record.trade_id), {}).get("buy", [])),
                seats_sell=tuple(by_trade.get((record.code, record.trade_id), {}).get("sell", [])),
            )
            for record in records
        ]

    async def get_dragon_tiger(self, trade_date: date | None = None) -> list[DragonTiger]:
        """龙虎榜（读 `lhb_record`）。

        与实时源的语义保持一致：同一只票可能因多个上榜原因各有一条记录，列表按 code 去重、
        保留 |净买入| 最大的一条；`buy_inst`/`sell_inst` 的**席位名称**库里没存（只有金额，
        见 `LhbDetail`），这里给空元组，金额看 `/market/dragon-tiger/detail`。
        """
        if trade_date is None:
            raise DataUnavailable("读库需要显式交易日")
        async with self._scope() as session:
            records = (
                await session.execute(select(LhbRecord).where(LhbRecord.trade_date == trade_date))
            ).scalars().all()
        if not records:
            raise DataUnavailable(
                f"本地库没有 {trade_date} 龙虎榜（16:00 后跑 sync_marketdata --what lhb）"
            )
        merged: dict[str, DragonTiger] = {}
        for record in records:
            item = DragonTiger(
                code=record.code,
                name=record.name or record.code,
                trade_date=trade_date,
                net_buy=record.net_buy or Decimal(0),
                buy_inst=(),
                sell_inst=(),
                reason=record.reason or "",
                as_of=_cn_at(trade_date, time(16, 0)),
                ingested_at=record.ingested_at,
                source="db",
            )
            prev = merged.get(item.code)
            if prev is None or abs(item.net_buy) > abs(prev.net_buy):
                merged[item.code] = item
        return list(merged.values())

    async def get_sector_flow(self, kind: str = "industry") -> list[SectorFlow]:
        """板块资金流 + 水位：两张表可能停在不同的交易日。

        水位 `sector_daily` 来自当日 clist 快照（`share`/`crowd` 只能从当天攒），资金流
        `sector_flow_daily` 是东财按日沉淀的 daykline。当日资金流还没落库时**不能填 0**——
        496 个板块整页 `¥0.00` 会被读成「今日资金全部持平」，实际是「今天没有数据」。
        正确处理：回退到最近一个有资金流的交易日，逐行标 `flow_missing`，让上层报 gap/stale。
        """
        async with self._scope() as session:
            latest = await session.scalar(
                select(SectorDaily.trade_date)
                .where(SectorDaily.kind == kind)
                .order_by(SectorDaily.trade_date.desc())
                .limit(1)
            )
            if latest is None:
                raise DataUnavailable(f"本地库没有 {kind} 板块数据")
            # 只往回找，不拿比水位更晚的资金流（否则等于用一个未来日填今天的行）
            flow_day = await session.scalar(
                select(func.max(SectorFlowDaily.trade_date)).where(
                    SectorFlowDaily.trade_date <= latest
                )
            )
            rows = (
                await session.execute(
                    select(SectorDaily).where(
                        SectorDaily.kind == kind, SectorDaily.trade_date == latest
                    )
                )
            ).scalars().all()
            flows = (
                {
                    row.board_code: row
                    for row in (
                        await session.execute(
                            select(SectorFlowDaily).where(
                                SectorFlowDaily.trade_date == flow_day
                            )
                        )
                    ).scalars().all()
                }
                if flow_day is not None
                else {}
            )
        result: list[SectorFlow] = []
        for row in rows:
            flow = flows.get(row.board_code)
            result.append(
                SectorFlow(
                    sector_code=row.board_code,
                    sector_name=row.board_name,
                    net_inflow=flow.main_net if flow else None,
                    level={
                        "share": str(row.share) if row.share is not None else None,
                        "rank_pct": str(row.rank_pct) if row.rank_pct is not None else None,
                        "crowd": str(row.crowd) if row.crowd is not None else None,
                        # 与东财实时路径（`eastmoney.py` 的 `level.net_inflow_pct`）同一个键名：
                        # 两条产线必须发同一组键，否则同一响应类型在 DB 路径上少一个字段，
                        # 前端永远显示「-」（审计 C3）。`main_pct` 列本身是 RATIO，原样透出。
                        "net_inflow_pct": (
                            str(flow.main_pct) if flow and flow.main_pct is not None else None
                        ),
                        "trade_date": latest.isoformat(),
                        "source": "db",
                    },
                    # as_of 取资金流的交易日（金额来自那天），水位日期在 level.trade_date
                    as_of=_cn_at(flow_day or latest, time(15, 0)),
                    ingested_at=row.ingested_at,
                    source="db",
                    kind=kind,
                    change_pct=flow.change_pct if flow else None,
                    amount=row.amount,
                    up_count=row.up_count or 0,
                    down_count=row.down_count or 0,
                    flow_trade_date=flow_day if flow else None,
                    flow_missing=flow is None,
                )
            )
        # 有资金流的行按净流入降序在前；缺数据的行沉底，但保留（前端可选择显示「—」）
        result.sort(key=lambda item: (item.net_inflow is None, -(item.net_inflow or 0)))
        return result


class DbKlineAdapter:
    """K 线库读：日线主存不复权原价，`adj_*` 是前复权派生列。"""

    def __init__(self, repo_scope: PoolScope) -> None:
        self._scope = repo_scope

    async def get_kline_daily(
        self, code: str, count: int = 120, adjust: str = "qfq", *, period: str = "1d"
    ) -> list[Kline]:
        if period != "1d":
            raise DataUnavailable("库内只有日线")
        from app.shared.kernel.trading_rules import normalize_code

        normalized = normalize_code(code)
        async with self._scope() as session:
            rows = (
                await session.execute(
                    select(KlineDaily)
                    .where(KlineDaily.code == normalized)
                    .order_by(KlineDaily.trade_date.desc())
                    .limit(count)
                )
            ).scalars().all()
        if not rows:
            raise DataUnavailable(f"本地库没有 {normalized} 的日线")
        bars = []
        for row in reversed(rows):
            if adjust == "qfq" and row.adj_close is not None:
                o, h, low, c = row.adj_open, row.adj_high, row.adj_low, row.adj_close
            else:
                o, h, low, c = row.open, row.high, row.low, row.close
            bars.append(
                Kline(
                    code=row.code,
                    trade_date=row.trade_date,
                    open=o or row.open,
                    high=h or row.high,
                    low=low or row.low,
                    close=c or row.close,
                    volume=row.volume,
                    amount=row.amount,
                    as_of=_cn_at(row.trade_date, time(15, 0)),
                    ingested_at=row.ingested_at,
                    source="db",
                )
            )
        return bars

    async def get_index_kline(
        self, index: str, count: int = 120, adjust: str = "none", *, period: str = "1d"
    ) -> list[Kline]:
        bars = await self.get_index_kline_all(index, adjust=adjust)
        return bars[-count:]

    async def get_index_kline_all(self, index: str, *, adjust: str = "none") -> list[Kline]:
        key = index.strip().lower()
        async with self._scope() as session:
            rows = (
                await session.execute(
                    select(IndexKline)
                    .where(IndexKline.code == key)
                    .order_by(IndexKline.trade_date.asc())
                )
            ).scalars().all()
        if not rows:
            raise DataUnavailable(f"本地库没有指数 {key} 的日线")
        return [
            Kline(
                code=row.code,
                trade_date=row.trade_date,
                open=row.open,
                high=row.high,
                low=row.low,
                close=row.close,
                volume=row.volume,
                amount=row.amount,
                as_of=_cn_at(row.trade_date, time(15, 0)),
                ingested_at=row.ingested_at,
                source="db",
            )
            for row in rows
        ]


class LockedFirstSnapshot:
    """先看库、库里没有再打上游；盘后时段优先读库（避免无谓请求被限流）。

    三池的「锁定」是软优先：本地库没有该日数据（早于三池落库起点、或当天同步失败）时
    回退上游——东财最多回溯 15 个交易日，更早的日期上游也会抛 `DataUnavailable`，
    由用例层转成 gap，而不是在这里假装没有数据。
    """

    def __init__(self, db: DbSnapshotAdapter, live) -> None:
        self._db = db
        self._live = live

    async def _locked(self, trade_date: date | None, ready_at: time) -> bool:
        return trade_date is not None and is_locked(trade_date, ready_at=ready_at)

    async def get_zt_pool(self, trade_date: date | None = None) -> list[ZtStock]:
        if await self._locked(trade_date, ZT_POOL_READY):
            try:
                return await self._db.get_zt_pool(trade_date)
            except DataUnavailable:
                logger.info("%s 涨停池库内为空，回退实时源", trade_date)
        return await self._live.get_zt_pool(trade_date)

    async def get_zb_pool(self, trade_date: date | None = None) -> list[ZbStock]:
        if await self._locked(trade_date, ZT_POOL_READY):
            try:
                return await self._db.get_zb_pool(trade_date)
            except DataUnavailable:
                logger.info("%s 炸板池库内为空，回退实时源", trade_date)
        return await self._live.get_zb_pool(trade_date)

    async def get_dt_pool(self, trade_date: date | None = None) -> list[DtStock]:
        if await self._locked(trade_date, ZT_POOL_READY):
            try:
                return await self._db.get_dt_pool(trade_date)
            except DataUnavailable:
                logger.info("%s 跌停池库内为空，回退实时源", trade_date)
        return await self._live.get_dt_pool(trade_date)

    async def get_sprint_pool(self, trade_date: date | None = None) -> list[SprintStock]:
        """强势股池：15:05 后读库（当日榜已定格），库内没有该日行再回退上游。"""
        if await self._locked(trade_date, ZT_POOL_READY):
            try:
                return await self._db.get_sprint_pool(trade_date)
            except DataUnavailable:
                logger.info("%s 强势股池库内为空，回退实时源", trade_date)
        return await self._live.get_sprint_pool()

    async def get_lhb_detail(self, trade_date: date | None = None, *, ready_at: time | None = None) -> list[LhbDetail]:
        if await self._locked(trade_date, ready_at or time(16, 0)):
            return await self._db.get_lhb_detail(trade_date)
        return await self._live.get_lhb_detail(trade_date)

    async def get_dragon_tiger(self, trade_date: date | None = None) -> list[DragonTiger]:
        """龙虎榜：16:00 后先读库，库内没有该日数据再回退上游（与三池同一套软优先语义）。"""
        if await self._locked(trade_date, DRAGON_TIGER_READY):
            try:
                return await self._db.get_dragon_tiger(trade_date)
            except DataUnavailable:
                logger.info("%s 龙虎榜库内为空，回退实时源", trade_date)
        return await self._live.get_dragon_tiger(trade_date)

    async def get_sector_flow(self, kind: str = "industry", **kwargs) -> list[SectorFlow]:
        # 板块资金流按「今天 15:30 之后」读库；盘中还是以实时接口为准
        if is_locked(now_cn().date(), now=now_cn(), ready_at=KLINE_READY):
            try:
                return await self._db.get_sector_flow(kind)
            except DataUnavailable:
                pass
        return await self._live.get_sector_flow(kind)


class LockedFirstKline:
    """日线/K 线：收盘后（15:30 起）优先读库；盘中仍走实时源，避免展示盘中的「半根」为终值。"""

    def __init__(self, db: DbKlineAdapter, live) -> None:
        self._db = db
        self._live = live

    async def _call(self, name: str, *args, **kwargs):
        if is_locked(now_cn().date(), ready_at=KLINE_READY):
            try:
                return await getattr(self._db, name)(*args, **kwargs)
            except DataUnavailable:
                logger.info("库内无 K 线数据，回退实时源：%s", name)
        return await getattr(self._live, name)(*args, **kwargs)

    async def get_kline_daily(self, code: str, count: int = 120, adjust: str = "qfq", *, period: str = "1d"):
        return await self._call("get_kline_daily", code, count, adjust, period=period)

    async def get_index_kline(self, index: str, count: int = 120, adjust: str = "none", *, period: str = "1d"):
        return await self._call("get_index_kline", index, count, adjust, period=period)

    async def get_index_kline_all(self, index: str, *, adjust: str = "none"):
        return await self._call("get_index_kline_all", index, adjust=adjust)


class DbQuoteAdapter:
    """盘后读库行情：收盘后到次日开盘前，用日线最后两根还原现价/昨收，避免无谓请求。

    只在前一根就是今天（说明今天的日线已入库）时生效；否则回退实时源。
    """

    def __init__(self, repo_scope: PoolScope) -> None:
        self._scope = repo_scope

    async def _bars(self, code: str) -> list[KlineDaily]:
        from app.shared.kernel.trading_rules import normalize_code

        async with self._scope() as session:
            return list(
                (
                    await session.execute(
                        select(KlineDaily)
                        .where(KlineDaily.code == normalize_code(code))
                        .order_by(KlineDaily.trade_date.desc())
                        .limit(2)
                    )
                ).scalars().all()
            )

    async def get_quote(self, code: str):
        from app.shared.kernel.errors import DataUnavailable
        from app.shared.kernel.trading_rules import limit_prices, normalize_code

        bars = await self._bars(code)
        if not bars or len(bars) < 1:
            raise DataUnavailable(f"本地库没有 {code} 的日线")
        latest = bars[0]
        if latest.trade_date != now_cn().date():
            raise DataUnavailable(f"{code} 最新日线是 {latest.trade_date}，今天未入库")
        prev_close = bars[1].close if len(bars) > 1 else latest.open
        change_pct = (latest.close - prev_close) / prev_close if prev_close else Decimal(0)
        normalized = normalize_code(code)
        up, down = limit_prices(prev_close, normalized, latest.code)
        from app.marketdata.infrastructure.models import Security

        async with self._scope() as session:
            name = await session.scalar(select(Security.name).where(Security.code == normalized))
        return Quote(
            code=normalized,
            name=name or normalized,
            price=latest.close,
            change_pct=change_pct,
            prev_close=prev_close,
            limit_up=up,
            limit_down=down,
            volume=latest.volume,
            amount=latest.amount or Decimal(0),
            as_of=_cn_at(latest.trade_date, time(15, 0)),
            ingested_at=latest.ingested_at,
            source="db",
            open=latest.open,
            high=latest.high,
            low=latest.low,
        )

    async def get_quotes(self, codes: list[str]) -> dict[str, Quote]:
        """批量行情：与 `QuotePort` 契约一致返回 `{规范化代码: Quote}`。

        返回 list 会让下游（`MarketDataMarketAdapter.quotes` 的 `raw.items()`）在盘后
        抛 `AttributeError` → 账户/持仓页 500。这里按代码建字典，单只缺日线只丢该只。
        """
        from app.shared.kernel.errors import DataUnavailable

        quotes: dict[str, Quote] = {}
        for code in codes:
            try:
                quote = await self.get_quote(code)
            except DataUnavailable:
                continue
            quotes[quote.code] = quote
        if not quotes:
            raise DataUnavailable("本地库没有可用日线")
        return quotes


class LockedFirstQuote:
    """15:30 后先读库（当日日线已入库时），否则走实时源。"""

    def __init__(self, db: DbQuoteAdapter, live) -> None:
        self._db = db
        self._live = live

    async def get_quote(self, code: str):
        from app.shared.kernel.errors import DataUnavailable

        if is_locked(now_cn().date(), ready_at=KLINE_READY):
            try:
                return await self._db.get_quote(code)
            except DataUnavailable:
                pass
        return await self._live.get_quote(code)

    async def get_quotes(self, codes: list[str]) -> dict[str, Quote]:
        from app.shared.kernel.errors import DataUnavailable

        if is_locked(now_cn().date(), ready_at=KLINE_READY):
            try:
                quotes = await self._db.get_quotes(codes)
                if len(quotes) == len(codes):
                    return quotes
            except DataUnavailable:
                pass
        return await self._live.get_quotes(codes)
