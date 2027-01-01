"""盘后读库适配器：盘面数据在「锁定时刻」之后一律从本地库读，不再打上游。

为什么要这样（见 `docs/time-semantics.md`）：
- 涨停池 15:05 后才最终、龙虎榜盘后当晚才陆续发布（通常 19:20 后），盘后上游返回的就是当日终值，反复请求只会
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

from app.marketdata.domain.lhb_primary import select_primary_trade_id
from app.marketdata.domain.models import (
    DragonTiger,
    DtStock,
    Kline,
    LhbDetail,
    LhbSeat,
    Quote,
    SectorFlow,
    SectorFlowPoint,
    SprintStock,
    ZbStock,
    ZtReason,
    ZtStock,
)
from app.marketdata.infrastructure.db_first import locked_first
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
from app.marketdata.infrastructure.models import (
    ZtReason as ZtReasonRow,
)
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import (
    CN_TZ,
    DRAGON_TIGER_READY,
    KLINE_READY,
    ZT_POOL_READY,
    combine_cn,
    is_locked,
    now_cn,
)

logger = logging.getLogger(__name__)

PoolScope = Callable[[], AbstractAsyncContextManager[object]]

# 盘后「数据已定格」的时刻：KLINE_READY 定义在 shared/kernel/time.py（日线 15:30），
# 这里保留同名导入给本模块既有调用方；三池 15:05 同样在 shared 常量表；龙虎榜的最早
# 落库时刻同样是 16:00（真实发布在盘后当晚，采集窗口轮询到 20:00，见 scheduler.LHB_*）。


def _cn_at(day: date, at: time) -> datetime:
    return combine_cn(day, at)


def _norm_code(code: str | None) -> str:
    """席位挂接/机构名归组的读侧 code 归一（C 路线评审 F2）。

    `lhb_record.code` / `lhb_seat.code` 都是 raw 写入口（不做归一，保持 append 语义），
    非东财导入 / 回放 / 未来适配器可能混写 `sh600000` / `600000` 两形态。读库挂接两侧
    都过 `normalize_code` 才不会因形态差静默丢席位；非法值按原样回退（读侧不因脏行抛）。
    """
    from app.shared.kernel.errors import InvalidArgument
    from app.shared.kernel.trading_rules import normalize_code

    raw = str(code or "")
    try:
        return normalize_code(raw)
    except InvalidArgument:
        return raw


def _seal_time(day: date, value) -> datetime | None:
    """库里首封/末封时间存的是 timestamptz（也兼容 time），统一还原成带时区 datetime。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=CN_TZ)
    return combine_cn(day, value)


def _inst_seat_names(seats) -> dict[tuple[str, str, str], tuple[str, ...]]:
    """`(code, trade_id, side)` → 机构专用席位名称（按名去重、保持 rank 顺序）。

    `lhb_seat.seat_type='inst'` 是东财标注的机构专用席位。空元组表示该榜单买卖五席里
    **没有机构专用席位**（顶级游资/营业部席位不算），不是席位没采集——完整席位看
    `get_lhb_detail` 的 `seats_buy`/`seats_sell`。
    """
    grouped: dict[tuple[str, str, str], list[str]] = {}
    for seat in seats:
        if seat.seat_type != "inst":
            continue
        names = grouped.setdefault((_norm_code(seat.code), seat.trade_id or "", seat.side), [])
        if seat.seat_name and seat.seat_name not in names:
            names.append(seat.seat_name)
    return {key: tuple(names) for key, names in grouped.items()}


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
            raise DataUnavailable(f"本地库没有 {trade_date} 涨停池数据（每日 15:05 采集后可用）")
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
            raise DataUnavailable(f"本地库没有 {trade_date} 炸板池数据（每日 15:05 采集后可用）")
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
            raise DataUnavailable(f"本地库没有 {trade_date} 跌停池数据（每日 15:05 采集后可用）")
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
            raise DataUnavailable(f"本地库没有 {trade_date} 强势股池数据（每日 15:06 采集后可用）")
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
                await session.execute(
                    select(LhbSeatRow)
                    .where(LhbSeatRow.trade_date == trade_date)
                    .order_by(
                        LhbSeatRow.code,
                        LhbSeatRow.trade_id,
                        LhbSeatRow.side,
                        LhbSeatRow.rank,
                    )
                )
            ).scalars().all()
        if not records:
            raise DataUnavailable(
                f"本地库没有 {trade_date} 龙虎榜数据（盘后当晚陆续发布，通常 19:20 后才落库；"
                "20:00 仍没有才算缺失）"
            )
        # 同一天同一只票可能有多条上榜记录（不同 TRADE_ID），席位必须按 trade_id 归组，
        # 否则「买一/卖一」与机构/北向合计会把另一条榜单的席位混进来。
        by_trade: dict[tuple[str, str], dict[str, list[LhbSeat]]] = {}
        for seat in seats:
            bucket = by_trade.setdefault(
                (_norm_code(seat.code), seat.trade_id or ""), {"buy": [], "sell": []}
            )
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
                seats_buy=tuple(
                    by_trade.get((_norm_code(record.code), record.trade_id), {}).get("buy", [])
                ),
                seats_sell=tuple(
                    by_trade.get((_norm_code(record.code), record.trade_id), {}).get("sell", [])
                ),
            )
            for record in records
        ]

    async def get_dragon_tiger(self, trade_date: date | None = None) -> list[DragonTiger]:
        """龙虎榜（读 `lhb_record` + `lhb_seat`）。

        与实时源的语义保持一致：同一只票可能因多个上榜原因各有一条记录，列表按 code 去重、
        保留 |净买入| 最大的一条。`buy_inst`/`sell_inst` 是该条榜单买卖五席里
        `seat_type='inst'`（机构专用）的席位名称，按名去重、保持 rank 顺序；空元组表示
        买/卖五席没有机构专用席位（游资营业部席位不算），不是席位没采集——完整席位看
        `/market/dragon-tiger/detail`。item 139 前这里无条件返回空元组，把「有 34/68 只
        股票带机构席位」硬说成「库里没存」。
        """
        if trade_date is None:
            raise DataUnavailable("读库需要显式交易日")
        async with self._scope() as session:
            records = (
                await session.execute(select(LhbRecord).where(LhbRecord.trade_date == trade_date))
            ).scalars().all()
            seats = (
                await session.execute(
                    select(LhbSeatRow)
                    .where(LhbSeatRow.trade_date == trade_date)
                    .order_by(
                        LhbSeatRow.code,
                        LhbSeatRow.trade_id,
                        LhbSeatRow.side,
                        LhbSeatRow.rank,
                    )
                )
            ).scalars().all()
        if not records:
            raise DataUnavailable(
                f"本地库没有 {trade_date} 龙虎榜数据（盘后当晚陆续发布，通常 19:20 后才落库；"
                "20:00 仍没有才算缺失）"
            )
        inst_names = _inst_seat_names(seats)
        # 补单#4（P2）：同票多榜记录折叠走共享选择器（|净额| 降序 + trade_id 升序），
        # 合并键过 `_norm_code`——旧写法用 raw `item.code` 建键 + 严格 `abs >`，
        # 混写日拆双行、等绝对净额时结果取决于 DB 返回序，与派生/评分/画像不同条。
        grouped: dict[str, list] = {}
        for record in records:
            grouped.setdefault(_norm_code(record.code), []).append(record)
        out: list[DragonTiger] = []
        for rows_in_group in grouped.values():
            chosen_id = select_primary_trade_id(
                (record.trade_id or "", record.net_buy) for record in rows_in_group
            )
            record = next(
                r for r in rows_in_group if (r.trade_id or "") == chosen_id
            )
            key = (_norm_code(record.code), record.trade_id or "")
            out.append(
                DragonTiger(
                    code=record.code,
                    name=record.name or record.code,
                    trade_date=trade_date,
                    net_buy=record.net_buy or Decimal(0),
                    buy_inst=inst_names.get((*key, "buy"), ()),
                    sell_inst=inst_names.get((*key, "sell"), ()),
                    reason=record.reason or "",
                    as_of=_cn_at(trade_date, time(16, 0)),
                    ingested_at=record.ingested_at,
                    source="db",
                )
            )
        return out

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
                        # 上游没有板块涨停/跌停家数；两条产线必须发同一组键（item 139）。
                        # 旧实现把 live 的 f104/f105 冒充成这两个键，DB 路径干脆没键。
                        "limit_up_count": None,
                        "limit_down_count": None,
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
                    # None 保持 None：「没采集」不能写成「0 家上涨」（item 139）
                    up_count=row.up_count,
                    down_count=row.down_count,
                    flow_trade_date=flow_day if flow else None,
                    flow_missing=flow is None,
                )
            )
        # 有资金流的行按净流入降序在前；缺数据的行沉底，但保留（前端可选择显示「—」）
        result.sort(key=lambda item: (item.net_inflow is None, -(item.net_inflow or 0)))
        return result

    async def get_zt_reasons(self, trade_date: date) -> list[ZtReason]:
        """涨停原因：15:06 采集落 `zt_reason`，盘后只读这里（同花顺源会随热度改口径）。"""
        if trade_date is None:
            raise DataUnavailable("读库需要显式交易日")
        async with self._scope() as session:
            rows = (
                await session.execute(
                    select(ZtReasonRow)
                    .where(ZtReasonRow.trade_date == trade_date)
                    .order_by(ZtReasonRow.code)
                )
            ).scalars().all()
        if not rows:
            raise DataUnavailable(
                f"本地库没有 {trade_date} 涨停原因（每日 15:06 采集后可用）"
            )
        return [
            ZtReason(
                trade_date=trade_date,
                code=row.code,
                name=row.name or row.code,
                reason=row.reason,
                tags=tuple(row.tags or ()),
                limit_up_type=row.limit_up_type,
                high_days=row.high_days,
                first_seal=row.first_seal,
                as_of=_cn_at(trade_date, ZT_POOL_READY),
                ingested_at=row.ingested_at,
                source="db",
            )
            for row in rows
        ]

    async def get_sector_flow_history(
        self, sector_code: str, days: int = 90
    ) -> list[SectorFlowPoint]:
        """板块资金流历史：15:40 采集落 `sector_flow_daily`，历史日是终值、只读库。

        库里只存完整行；任一金额/价格列为 NULL 的行跳过（缺数据不当 0）。
        """
        board_code = sector_code.upper()
        async with self._scope() as session:
            rows = (
                await session.execute(
                    select(SectorFlowDaily)
                    .where(SectorFlowDaily.board_code == board_code)
                    .order_by(SectorFlowDaily.trade_date.desc())
                    .limit(days)
                )
            ).scalars().all()
        points: list[SectorFlowPoint] = []
        for row in reversed(rows):  # 时间升序返回，与上游 daykline 一致
            filled = (
                row.main_net,
                row.main_pct,
                row.small_net,
                row.mid_net,
                row.big_net,
                row.super_net,
                row.close,
                row.change_pct,
            )
            if any(value is None for value in filled):
                continue
            points.append(
                SectorFlowPoint(
                    trade_date=row.trade_date,
                    main_net=row.main_net,
                    main_pct=row.main_pct,
                    small_net=row.small_net,
                    mid_net=row.mid_net,
                    big_net=row.big_net,
                    super_net=row.super_net,
                    close=row.close,
                    change_pct=row.change_pct,
                    source="db",
                )
            )
        if not points:
            raise DataUnavailable(
                f"本地库没有 {board_code} 的板块资金流历史（每日 15:40 采集后可用）"
            )
        return points


class DbKlineAdapter:
    """K 线库读：日线主存不复权原价，`adj_*` 是前复权派生列。"""

    def __init__(self, repo_scope: PoolScope) -> None:
        self._scope = repo_scope

    async def get_kline_daily(
        self, code: str, count: int | None = 120, adjust: str = "qfq", *, period: str = "1d"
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

    async def get_kline_daily_all(self, code: str, *, adjust: str = "qfq") -> list[Kline]:
        return await self.get_kline_daily(code, count=None, adjust=adjust)

    async def get_index_kline(
        self, index: str, count: int | None = 120, adjust: str = "none", *, period: str = "1d"
    ) -> list[Kline]:
        bars = await self.get_index_kline_all(index, adjust=adjust)
        return bars if count is None else bars[-count:]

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
    """定格后只读库（DB-first）：三池 15:05、龙虎榜 16:00、板块资金流 15:30。

    龙虎榜的 16:00 是「最早可能落库」的下界，真实发布在盘后当晚（通常 19:20 后）；
    采集窗口 17:00–20:00 每 5 分钟轮询，库空就是还没发布，照旧转 gap（不回源）。

    **库空不回源**（item 117，2026-11-23 owner 口径）：盘后上游能给的也是同一份终值，
    缺的只是采集任务那一跑；行情页对同一接口 3–10 秒轮询一次，回源会变成持续重试。
    库空就抛 `DataUnavailable`，由用例层转成 `gap`（前端空表 + 缺口说明），
    等 `system` 的采集调度补齐。盘中（未定格）照旧走实时源——那时库里的还不是终值。
    """

    def __init__(self, db: DbSnapshotAdapter, live) -> None:
        self._db = db
        self._live = live

    async def _locked(self, trade_date: date | None, ready_at: time) -> bool:
        return trade_date is not None and is_locked(trade_date, ready_at=ready_at)

    async def get_zt_pool(self, trade_date: date | None = None) -> list[ZtStock]:
        return await locked_first(
            locked=await self._locked(trade_date, ZT_POOL_READY),
            label=f"{trade_date} 涨停池",
            read_db=lambda: self._db.get_zt_pool(trade_date),
            read_live=lambda: self._live.get_zt_pool(trade_date),
        )

    async def get_zb_pool(self, trade_date: date | None = None) -> list[ZbStock]:
        return await locked_first(
            locked=await self._locked(trade_date, ZT_POOL_READY),
            label=f"{trade_date} 炸板池",
            read_db=lambda: self._db.get_zb_pool(trade_date),
            read_live=lambda: self._live.get_zb_pool(trade_date),
        )

    async def get_dt_pool(self, trade_date: date | None = None) -> list[DtStock]:
        return await locked_first(
            locked=await self._locked(trade_date, ZT_POOL_READY),
            label=f"{trade_date} 跌停池",
            read_db=lambda: self._db.get_dt_pool(trade_date),
            read_live=lambda: self._live.get_dt_pool(trade_date),
        )

    async def get_sprint_pool(self, trade_date: date | None = None) -> list[SprintStock]:
        return await locked_first(
            locked=await self._locked(trade_date, ZT_POOL_READY),
            label=f"{trade_date} 强势股池",
            read_db=lambda: self._db.get_sprint_pool(trade_date),
            read_live=lambda: self._live.get_sprint_pool(),
        )

    async def get_lhb_detail(
        self, trade_date: date | None = None, *, ready_at: time | None = None
    ) -> list[LhbDetail]:
        return await locked_first(
            locked=await self._locked(trade_date, ready_at or DRAGON_TIGER_READY),
            label=f"{trade_date} 龙虎榜明细",
            read_db=lambda: self._db.get_lhb_detail(trade_date),
            read_live=lambda: self._live.get_lhb_detail(trade_date),
        )

    async def get_dragon_tiger(self, trade_date: date | None = None) -> list[DragonTiger]:
        return await locked_first(
            locked=await self._locked(trade_date, DRAGON_TIGER_READY),
            label=f"{trade_date} 龙虎榜",
            read_db=lambda: self._db.get_dragon_tiger(trade_date),
            read_live=lambda: self._live.get_dragon_tiger(trade_date),
        )

    async def get_sector_flow(
        self, kind: str = "industry", *, now: datetime | None = None
    ) -> list[SectorFlow]:
        """板块资金流按「今天 15:30 之后」读库；盘中还是以实时接口为准。

        `now` 只为把定格判定变成可注入（测试给固定时刻），生产不传时仍取真实墙上时间。
        """
        moment = now or now_cn()
        return await locked_first(
            locked=is_locked(moment.date(), now=moment, ready_at=KLINE_READY),
            label=f"{kind} 板块资金流",
            read_db=lambda: self._db.get_sector_flow(kind),
            read_live=lambda: self._live.get_sector_flow(kind),
        )


class LockedFirstZtReasons:
    """涨停原因：15:05 后只读库（同花顺当天口径 15:05 定格），盘中照旧走源。

    与三池同一个理由：盘后回源拿不到更多信息，只会让涨停天梯/个股详情反复打同花顺。
    """

    def __init__(self, db: DbSnapshotAdapter, live) -> None:
        self._db = db
        self._live = live

    async def get_zt_reasons(self, trade_date: date | None = None) -> list[ZtReason]:
        locked = trade_date is not None and is_locked(trade_date, ready_at=ZT_POOL_READY)
        return await locked_first(
            locked=locked,
            label=f"{trade_date} 涨停原因",
            read_db=lambda: self._db.get_zt_reasons(trade_date),
            read_live=lambda: self._live.get_zt_reasons(trade_date),
        )


class LockedFirstKline:
    """日线/K 线：收盘后（15:30 起）优先读库；盘中仍走实时源，避免展示盘中的「半根」为终值。

    **这里保留库空回源**（item 117 里唯一例外的读路径，理由可查）：`kline_daily` 的当日截面
    长期不齐——全市场 5900 只按 0.9s/只节流要 1.5 小时，日更任务单次预算只有 15 分钟
    （`KLINE_TASK_BUDGET_SECONDS`），收盘后大半个市场当天这根日线还没进库。要是不回源，
    盘后打开个股 K 线会大面积 404。等采集片把日更换成「盘后一次批量快照」后，
    把 `fallback_when_empty` 改回 False 即可，配置点只在这一个类。
    """

    def __init__(self, db: DbKlineAdapter, live) -> None:
        self._db = db
        self._live = live

    async def _call(self, name: str, *args, **kwargs):
        return await locked_first(
            locked=is_locked(now_cn().date(), ready_at=KLINE_READY),
            label=f"K 线 {name}",
            read_db=lambda: getattr(self._db, name)(*args, **kwargs),
            read_live=lambda: getattr(self._live, name)(*args, **kwargs),
            fallback_when_empty=True,
        )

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
    """15:30 后先读库（当日日线已入库时），否则走实时源。

    与 K 线同一条理由保留回源：`DbQuoteAdapter` 要求「库内最新一根就是今天」，
    而当日日线截面不齐（见 `LockedFirstKline`），所以盘后大部分票仍会回源；
    周末/节假日也一样（库里最新是上个交易日）。逐只回源不放大成本，先保住价不缺口。
    """

    def __init__(self, db: DbQuoteAdapter, live) -> None:
        self._db = db
        self._live = live

    async def get_quote(self, code: str):
        return await locked_first(
            locked=is_locked(now_cn().date(), ready_at=KLINE_READY),
            label="单只行情",
            read_db=lambda: self._db.get_quote(code),
            read_live=lambda: self._live.get_quote(code),
            fallback_when_empty=True,
        )

    async def get_quotes(self, codes: list[str]) -> dict[str, Quote]:
        # 批量不能「部分命中就用库」：持仓/账户页按返回的字典逐只取值，少一只就是少一行，
        # 页面看起来像「这只没持仓」。所以要么整批齐、要么整批走实时源（一次批量请求）。
        if is_locked(now_cn().date(), ready_at=KLINE_READY):
            try:
                quotes = await self._db.get_quotes(codes)
                if len(quotes) == len(set(codes)):
                    return quotes
                logger.info("批量行情库内只齐 %d/%d 只，整批回退实时源", len(quotes), len(set(codes)))
            except DataUnavailable:
                pass
        return await self._live.get_quotes(codes)
