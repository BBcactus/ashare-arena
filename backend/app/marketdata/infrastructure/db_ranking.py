"""排行读库适配器：把 `/market/ranking` 从「每次请求打上游」切成「盘后读库」。

为什么（item 172）：排行页 3 秒轮询，原来每一轮都要东财 clist 分页（1–2 块 × 0.9s 限速），
而 15:30 之后当日截面已是终值，库里本来就有原料——`kline_daily` 的全市场当日成交/涨跌 +
`securities.float_shares`。缺的只是没人把这两张表拼起来，换手率只能向上游要 f8。

口径（`docs/data-model.md` §换手率）：
- 截面 = `kline_daily` 里**最新一个有数据的交易日**，不是「今天」：节假日、当日采集失败时，
  最新那天才是手里真正能当终值用的数据，也是唯一不会把半根日线当收盘价的选择；
- 换手率 = 当日成交量 ÷ 流通股本，用 `domain/turnover.py` 算（库内算，不再向上游要）；
- 排序在 SQL 侧做（分页必须正确），换手率用同一个除法表达式排序，NULL 一律排最后
  （没采到分母的票沉底，而不是被当成 0 换手率排到「最不活跃」）；
- 缺 `float_shares` 的票换手率是 `None`，前端显示「—」（缺数据不当 0）。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Numeric, cast, func, select

from app.marketdata.domain.models import RankingItem, RankingPage
from app.marketdata.domain.ports import RankingPort
from app.marketdata.domain.turnover import turnover_rate
from app.marketdata.infrastructure.db_first import locked_first
from app.marketdata.infrastructure.db_snapshot import KLINE_READY
from app.marketdata.infrastructure.models import KlineDaily, Security
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.time import MARKET_CLOSE, combine_cn, is_locked, now_cn

logger = logging.getLogger(__name__)

#: 旧接口 `count` 的上限，与东财适配器保持一致。
MAX_COUNT = 500
DB_EVIDENCE = "本地库 kline_daily 当日截面 + securities.float_shares（换手率 = 当日成交量 ÷ 流通股本）"
UPSTREAM_EVIDENCE = "东财 push2 clist/get（沪深京 A 股；涨跌幅/换手率 ÷100 转比例）"

#: 排序白名单 → 排序列。换手率是库内派生列，上游没有。
_SORTS = ("change_pct", "volume", "amount", "turnover_rate")

RankingScope = Callable[[], AbstractAsyncContextManager[object]]


def _sort_column(sort: str):
    """排序列。换手率用 `volume / nullif(float_shares, 0)`，与 Python 侧同一除法口径。"""
    if sort == "turnover_rate":
        return cast(KlineDaily.volume, Numeric) / func.nullif(Security.float_shares, 0)
    return {
        "change_pct": KlineDaily.change_pct,
        "volume": KlineDaily.volume,
        "amount": KlineDaily.amount,
    }[sort]


class DbRankingAdapter:
    """`RankingPort` 的读库实现（盘后由 `LockedFirstRanking` 择时调用）。"""

    source_note = DB_EVIDENCE

    def __init__(self, scope: RankingScope) -> None:
        self._scope = scope

    async def get_ranking_page(
        self,
        *,
        sort: str = "change_pct",
        direction: str = "desc",
        page: int = 1,
        page_size: int = 100,
    ) -> RankingPage:
        if sort not in _SORTS:
            raise InvalidArgument(f"sort 仅支持 {sorted(_SORTS)}")
        if direction not in ("asc", "desc"):
            raise InvalidArgument("direction 仅支持 asc / desc")
        if page < 1:
            raise InvalidArgument("page 必须 ≥ 1")
        if page_size < 1:
            raise InvalidArgument("page_size 必须 ≥ 1")
        async with self._scope() as session:
            day = await _latest_trade_date(session)
            if day is None:
                raise DataUnavailable("本地库还没有日线，无法出排行（等 kline 采集）")
            total = await _count_on(session, day)
            if not total:
                raise DataUnavailable(f"本地库没有 {day.isoformat()} 的日线截面")
            last_page = max(1, -(-total // page_size))
            target = min(page, last_page)  # 越界页收敛到最后一页，与上游适配器同口径
            rows = await _fetch(session, day, sort, direction, target, page_size)
        return RankingPage(items=[_item_of(row, day) for row in rows], total=total)

    async def get_ranking(
        self, *, sort: str = "change_pct", direction: str = "desc", count: int = 100
    ) -> list[RankingItem]:
        """旧接口：排序后前 count 条（上限 500，一次查完）。"""
        if not 1 <= count <= MAX_COUNT:
            raise InvalidArgument(f"count 必须在 1..{MAX_COUNT}")
        page = await self.get_ranking_page(
            sort=sort, direction=direction, page=1, page_size=min(count, MAX_COUNT)
        )
        return page.items[:count]


class LockedFirstRanking:
    """日线定格（15:30）后读库、盘中走实时源。

    盘中不能读库：那半根日线是当时的价，当收盘价算收盘涨幅会骗人（`docs/time-semantics.md`）。
    库空时**允许回源**（`fallback_when_empty=True`）：本库结构上确实可能缺当日截面
    （首次部署 kline 还没采、上游当天没出数），这时宁可慢一点给真数据，也不给空列表。
    """

    def __init__(
        self, db: RankingPort, live: RankingPort, *, ready_at=KLINE_READY, clock=now_cn
    ) -> None:
        self._db = db
        self._live = live
        self._ready_at = ready_at
        self._clock = clock

    def _locked(self) -> bool:
        return is_locked(self._clock().date(), now=self._clock(), ready_at=self._ready_at)

    @property
    def source_note(self) -> str:
        """证据口径（写进 ToolResult.evidence）：此刻会走哪条路就说哪条。"""
        if self._locked():
            return getattr(self._db, "source_note", DB_EVIDENCE)
        return getattr(self._live, "source_note", UPSTREAM_EVIDENCE)

    async def get_ranking_page(self, **kwargs) -> RankingPage:
        return await locked_first(
            locked=self._locked(),
            label="全市场排行",
            read_db=lambda: self._db.get_ranking_page(**kwargs),
            read_live=lambda: self._live.get_ranking_page(**kwargs),
            fallback_when_empty=True,
        )

    async def get_ranking(self, **kwargs) -> list[RankingItem]:
        return await locked_first(
            locked=self._locked(),
            label="全市场排行",
            read_db=lambda: self._db.get_ranking(**kwargs),
            read_live=lambda: self._live.get_ranking(**kwargs),
            fallback_when_empty=True,
        )


async def _latest_trade_date(session) -> date | None:
    return await session.scalar(select(func.max(KlineDaily.trade_date)))


async def _count_on(session, day: date) -> int:
    return (
        await session.scalar(
            select(func.count())
            .select_from(KlineDaily)
            .join(Security, Security.code == KlineDaily.code)
            .where(KlineDaily.trade_date == day)
        )
        or 0
    )


async def _fetch(session, day: date, sort: str, direction: str, page: int, page_size: int):
    column = _sort_column(sort)
    order = column.desc() if direction == "desc" else column.asc()
    stmt = (
        select(
            KlineDaily.code,
            Security.name,
            KlineDaily.close,
            KlineDaily.change_pct,
            KlineDaily.volume,
            KlineDaily.amount,
            Security.float_shares,
            KlineDaily.ingested_at,
        )
        .join(Security, Security.code == KlineDaily.code)
        .where(KlineDaily.trade_date == day)
        .order_by(order.nulls_last(), KlineDaily.code)  # 代码兜底：同值行顺序稳定，翻页不跳票
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    result = await session.execute(stmt)
    return result.all()


def _item_of(row, day: date) -> RankingItem:
    close: Decimal | None = row.close
    return RankingItem(
        code=row.code,
        name=row.name,
        price=close,
        change_pct=row.change_pct,
        volume=row.volume,
        amount=row.amount,
        turnover_rate=turnover_rate(row.volume, row.float_shares),
        as_of=_as_of(day, row.ingested_at),
        ingested_at=row.ingested_at,
        source="db",
    )


def _as_of(day: date, ingested_at: datetime) -> datetime:
    """事实时点：收盘截面就是 15:00；采集晚于收盘（补采）时，取实际入库时刻。"""
    close = combine_cn(day, MARKET_CLOSE)
    return max(close, ingested_at)
