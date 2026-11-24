"""相对强度读路径（item 176）：全市场收盘截面 + 板块归属 + 指数收盘。

为什么单独一个适配器：`sync_repository.py` 是采集侧写路径，已经两千多行；RS 是**纯读**
且只碰 5 张表（`kline_daily` / `securities` / `sector_member` / `sector_meta` /
`index_kline`），单独放一处才好单独测「一次查询出全市场」。

性能口径（实测见 `docs/relative-strength.md`）：全市场 5576 只 × 20/60 两档窗口**一次
SQL** 出数（`trade_date` 截面 + 每个锚点日 `coalesce(当日收盘, 之前最后一根)`），热库约
35ms。不做逐股查询（N+1），也不在 SQL 里对 34 万行 `array_agg(... order by ...)` 排序
（实测 ~400ms，慢一个数量级）。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import date

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketdata.domain.relative_strength import (
    WindowCloses,
    WindowClosesSnapshot,
    normalize_windows,
)
from app.marketdata.infrastructure.models import (
    IndexKline,
    IndexMeta,
    KlineDaily,
    SectorMember,
    SectorMeta,
    Security,
)
from app.shared.kernel.errors import DataUnavailable

RepoScope = Callable[[], AbstractAsyncContextManager[object]]
#: 交易日历的锚（上证指数日线，与 A 股交易日一一对应）。
CALENDAR_INDEX = "sh"


class DbRelativeStrengthAdapter:
    """`RelativeStrengthPort` 的读库实现（只读，不开写事务）。"""

    def __init__(self, scope: RepoScope) -> None:
        self._scope = scope

    async def market_window_closes(self, windows: Sequence[int]) -> WindowClosesSnapshot:
        wanted = normalize_windows(windows)
        async with self._scope() as session:
            day = await session.scalar(select(func.max(KlineDaily.trade_date)))
            if day is None:
                raise DataUnavailable("本地库还没有日线，算不了相对强度（等 kline 采集）")
            anchors = _anchors_of(await _calendar(session, day, max(wanted) + 1), wanted)
            if not anchors:
                raise DataUnavailable(
                    f"本地库交易日历不足，回看不到第 {max(wanted)} 个交易日"
                )
            rows = await _fetch_market_closes(session, day, anchors)
            if not rows:
                raise DataUnavailable(f"本地库没有 {day.isoformat()} 的日线截面")
        return WindowClosesSnapshot(
            trade_date=day,
            anchors=anchors,
            rows=[_row_of(row, tuple(anchors)) for row in rows],
        )

    async def stock_window_closes(
        self, code: str, windows: Sequence[int]
    ) -> WindowClosesSnapshot | None:
        wanted = normalize_windows(windows)
        async with self._scope() as session:
            latest = (
                await session.execute(
                    select(
                        KlineDaily.trade_date,
                        KlineDaily.close,
                        KlineDaily.ingested_at,
                        Security.name,
                    )
                    .outerjoin(Security, Security.code == KlineDaily.code)
                    .where(KlineDaily.code == code)
                    .order_by(KlineDaily.trade_date.desc())
                    .limit(1)
                )
            ).first()
            if latest is None:
                return None
            # 停牌股按它**自己的最后交易日**前推窗口，不拿全市场最新日当锚点：否则锚点和
            # 「当前」是同一根日线，收益恒为 0，RS 会变成假数。
            anchors = _anchors_of(
                await _calendar(session, latest.trade_date, max(wanted) + 1), wanted
            )
            closes = await _fetch_code_closes(session, code, anchors)
        return WindowClosesSnapshot(
            trade_date=latest.trade_date,
            anchors=anchors,
            rows=[
                WindowCloses(
                    code=code,
                    name=latest.name,
                    close_now=latest.close,
                    trade_date=latest.trade_date,
                    ingested_at=latest.ingested_at,
                    closes=closes,
                )
            ],
        )

    async def index_window_closes(
        self, code: str, windows: Sequence[int]
    ) -> WindowClosesSnapshot | None:
        wanted = normalize_windows(windows)
        async with self._scope() as session:
            meta = (
                await session.execute(
                    select(IndexMeta.code, IndexMeta.name).where(IndexMeta.code == code)
                )
            ).first()
            if meta is None:
                return None
            market_day = await session.scalar(select(func.max(KlineDaily.trade_date)))
            if market_day is None:
                raise DataUnavailable("本地库还没有日线，算不了相对强度（等 kline 采集）")
            anchors = _anchors_of(
                await _calendar(session, market_day, max(wanted) + 1), wanted
            )
            row = (
                await session.execute(
                    text(_index_closes_sql(anchors)),
                    {"code": code, "t": market_day, **_anchor_params(anchors)},
                )
            ).first()
        if row is None or row.close_now is None:
            return None
        return WindowClosesSnapshot(
            trade_date=row.trade_date,
            anchors=anchors,
            rows=[
                WindowCloses(
                    code=meta.code,
                    name=meta.name,
                    close_now=row.close_now,
                    trade_date=row.trade_date,
                    ingested_at=row.ingested_at,
                    closes={
                        window: getattr(row, f"close_{i}", None)
                        for i, window in enumerate(anchors)
                    },
                )
            ],
        )

    async def industry_memberships(self) -> list[dict[str, str]]:
        async with self._scope() as session:
            rows = (
                await session.execute(
                    select(
                        SectorMember.code, SectorMember.board_code, SectorMeta.board_name
                    )
                    .join(SectorMeta, SectorMeta.board_code == SectorMember.board_code)
                    .where(SectorMeta.kind == "industry")
                )
            ).all()
        return [
            {"code": r.code, "board_code": r.board_code, "board_name": r.board_name}
            for r in rows
        ]

    async def sector_meta_row(self, board_code: str) -> dict[str, str] | None:
        async with self._scope() as session:
            row = (
                await session.execute(
                    select(
                        SectorMeta.board_code, SectorMeta.board_name, SectorMeta.kind
                    ).where(SectorMeta.board_code == board_code)
                )
            ).first()
        if row is None:
            return None
        return {
            "board_code": row.board_code,
            "board_name": row.board_name,
            "kind": row.kind,
        }

    async def sector_member_codes(self, board_code: str) -> list[str]:
        async with self._scope() as session:
            rows = (
                await session.execute(
                    select(SectorMember.code)
                    .where(SectorMember.board_code == board_code)
                    .order_by(SectorMember.code)
                )
            ).all()
        return [r.code for r in rows]


def _anchors_of(calendar: Sequence[date], windows: Sequence[int]) -> dict[int, date]:
    """`calendar` 是「最新日 → 更早」的降序交易日；日历不够长时该窗口直接不收。"""
    return {w: calendar[w] for w in windows if w < len(calendar)}


def _anchor_params(anchors: dict[int, date]) -> dict[str, date]:
    return {f"a{i}": day for i, day in enumerate(anchors.values())}


async def _calendar(session: AsyncSession, on_or_before: date, limit: int) -> list[date]:
    """交易日历 = 上证指数日线里出现过的日期（降序，含 `on_or_before`）。

    为什么不用 `select distinct trade_date from kline_daily`：那要对全市场索引做
    distinct，实测 120–170ms，是整条链路最慢的一步；指数日线与 A 股交易日完全一致，
    61 行只要 1ms。指数没采到 `on_or_before`（数据缺口）时退回全市场 distinct——口径
    仍然对，只是慢一点，锚点不会错一天。
    """
    dates = list(
        await session.scalars(
            select(IndexKline.trade_date)
            .where(
                IndexKline.code == CALENDAR_INDEX,
                IndexKline.trade_date <= on_or_before,
            )
            .order_by(IndexKline.trade_date.desc())
            .limit(limit)
        )
    )
    if dates and dates[0] == on_or_before:
        return dates
    stmt = (
        select(KlineDaily.trade_date)
        .where(KlineDaily.trade_date <= on_or_before)
        .distinct()
        .order_by(KlineDaily.trade_date.desc())
        .limit(limit)
    )
    return list(await session.scalars(stmt))


def _market_closes_sql(anchors: dict[int, date]) -> str:
    ctes = [
        f"a{i} as (select code, close from kline_daily where trade_date = :a{i})"
        for i in range(len(anchors))
    ]
    picks = [
        f"coalesce(a{i}.close, (select b.close from kline_daily b "
        f"where b.code = n.code and b.trade_date < :a{i} "
        f"order by b.trade_date desc limit 1)) as close_{i}"
        for i in range(len(anchors))
    ]
    joins = " ".join(f"left join a{i} using (code)" for i in range(len(anchors)))
    return (
        "with n as (select code, close, trade_date, ingested_at "
        "from kline_daily where trade_date = :t), "
        + ", ".join(ctes)
        + " select n.code, s.name, n.close as close_now, n.trade_date, n.ingested_at, "
        + ", ".join(picks)
        + " from n "
        + joins
        + " join securities s on s.code = n.code"
    )


async def _fetch_market_closes(
    session: AsyncSession, day: date, anchors: dict[int, date]
):
    sql = _market_closes_sql(anchors)
    result = await session.execute(text(sql), {"t": day, **_anchor_params(anchors)})
    return result.all()


async def _fetch_code_closes(
    session: AsyncSession, code: str, anchors: dict[int, date]
):
    if not anchors:
        return {}
    params: dict[str, object] = {"code": code}
    picks = []
    for i, (window, day) in enumerate(anchors.items()):
        params[f"a{i}"] = day
        picks.append(
            f"coalesce((select close from kline_daily where code = :code "
            f"and trade_date = :a{i}), (select close from kline_daily "
            f"where code = :code and trade_date < :a{i} "
            f"order by trade_date desc limit 1)) as close_{i}"
        )
    row = (await session.execute(text(f"select {', '.join(picks)}"), params)).first()
    if row is None:
        return {}
    return {window: getattr(row, f"close_{i}", None) for i, window in enumerate(anchors)}


def _index_latest(column: str, alias: str) -> str:
    """指数「≤ 某日最后一根」的标量子查询（指数该日停更时前向填充，不写 0）。"""
    return (
        f"(select i.{column} from index_kline i where i.code = :code "
        f"and i.trade_date <= :t order by i.trade_date desc limit 1) as {alias}"
    )


def _index_closes_sql(anchors: dict[int, date]) -> str:
    picks = [
        _index_latest("close", "close_now"),
        _index_latest("trade_date", "trade_date"),
        _index_latest("ingested_at", "ingested_at"),
    ]
    for i in range(len(anchors)):
        picks.append(
            f"(select i.close from index_kline i where i.code = :code "
            f"and i.trade_date <= :a{i} order by i.trade_date desc limit 1) as close_{i}"
        )
    return "select " + ", ".join(picks)


def _row_of(row, windows: Sequence[int]) -> WindowCloses:
    return WindowCloses(
        code=row.code,
        name=row.name,
        close_now=row.close_now,
        trade_date=row.trade_date,
        ingested_at=row.ingested_at,
        closes={w: getattr(row, f"close_{i}", None) for i, w in enumerate(windows)},
    )
