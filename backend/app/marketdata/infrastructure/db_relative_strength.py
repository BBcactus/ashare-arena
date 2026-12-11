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

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime, timedelta
from time import monotonic

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketdata.domain.index_catalog import find_index
from app.marketdata.domain.models import IndexQuote, LiveScreenQuote, LiveScreenQuoteBatch
from app.marketdata.domain.relative_strength import (
    WindowCloses,
    WindowClosesSnapshot,
    normalize_windows,
)
from app.marketdata.domain.trading_days import is_trading_day
from app.marketdata.infrastructure.models import (
    IndexKline,
    IndexMeta,
    KlineDaily,
    SectorMember,
    SectorMeta,
    Security,
)
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import is_continuous_trading, now_cn, to_cn

logger = logging.getLogger(__name__)

RepoScope = Callable[[], AbstractAsyncContextManager[AsyncSession]]
LiveQuoteFetcher = Callable[[Sequence[str]], Awaitable[LiveScreenQuoteBatch]]
LiveIndexQuoteFetcher = Callable[[Sequence[str]], Awaitable[Mapping[str, IndexQuote]]]
#: 交易日历的锚（上证指数日线，与 A 股交易日一一对应）。
CALENDAR_INDEX = "sh"
#: 实时报价最多允许多旧：上游冻结/断线时宁可回退上一交易日，也不把旧价冒充实时。
REALTIME_MAX_AGE = timedelta(seconds=180)
#: 实时截面要求的最低报价覆盖率。页级失败已单独拒绝；这里防的是上游只回一小撮。
REALTIME_MIN_COVERAGE = 0.8
#: 全市场 clist 批量报价的进程内缓存 TTL（秒）：单票与榜单会并发打同一份截面。
REALTIME_QUOTE_TTL = 10.0


class DbRelativeStrengthAdapter:
    """`RelativeStrengthPort` 的读库实现（只读，不开写事务）。"""

    def __init__(
        self,
        scope: RepoScope,
        *,
        live_quotes: LiveQuoteFetcher | None = None,
        live_index_quotes: LiveIndexQuoteFetcher | None = None,
        clock: Callable[[], datetime] = now_cn,
        quote_ttl: float = REALTIME_QUOTE_TTL,
    ) -> None:
        self._scope = scope
        self._live_quotes = live_quotes
        self._live_index_quotes = live_index_quotes
        self._clock = clock
        self._quote_ttl = quote_ttl
        self._quote_cache: tuple[float, LiveScreenQuoteBatch] | None = None
        self._quote_lock = asyncio.Lock()

    async def market_window_closes(self, windows: Sequence[int]) -> WindowClosesSnapshot:
        wanted = normalize_windows(windows)
        moment = to_cn(self._clock())
        async with self._scope() as session:
            day = await session.scalar(select(func.max(KlineDaily.trade_date)))
            if day is None:
                raise DataUnavailable("本地库还没有日线，算不了相对强度（等 kline 采集）")
            calendar = await _calendar(session, day, max(wanted) + 2)
        anchors = _anchors_of(calendar, wanted)
        if not anchors:
            raise DataUnavailable(f"本地库交易日历不足，回看不到第 {max(wanted)} 个交易日")

        # 盘中：先拿实时价，再决定截面日期。锚点要跟着往前挪一天（见 _live_calendar），
        # 否则 close_T 换成今天的实时价、锚点却还停在上一天，窗口会少一个交易日。
        live_day = realtime_session_day(moment, day)
        quotes: dict[str, LiveScreenQuote] | None = None
        quote_as_of: datetime | None = None
        if live_day is not None:
            async with self._scope() as session:
                codes = list(await session.scalars(select(Security.code)))
            batch = await self._live_quote_batch(codes)
            quote_as_of = realtime_quote_as_of(batch, moment, live_day) if batch else None
            if quote_as_of is not None and batch is not None:
                quotes = {row.code: row for row in batch.rows}
                anchors = _anchors_of(_live_calendar(calendar, live_day), wanted)

        rows = await self._market_rows(day, anchors, wanted)
        if quotes is not None and quote_as_of is not None and live_day is not None:
            coverage = quote_coverage(rows, quotes)
            if coverage >= REALTIME_MIN_COVERAGE:
                return WindowClosesSnapshot(
                    trade_date=live_day,
                    anchors=anchors,
                    rows=overlay_live_closes(rows, quotes, live_day, moment),
                    realtime=True,
                    as_of=quote_as_of,
                )
            logger.info(
                "RS 实时报价覆盖率 %.1f%% < %.0f%%，回退日线截面",
                coverage * 100,
                REALTIME_MIN_COVERAGE * 100,
            )
            # 覆盖率不足说明上游只回了一小撮，不能拿它算分位；按日线锚点重取一次。
            anchors = _anchors_of(calendar, wanted)
            rows = await self._market_rows(day, anchors, wanted)
        return WindowClosesSnapshot(trade_date=day, anchors=anchors, rows=rows)

    async def _market_rows(
        self, day: date, anchors: dict[int, date], wanted: Sequence[int]
    ) -> list[WindowCloses]:
        async with self._scope() as session:
            rows = await _fetch_market_closes(session, day, anchors)
            if not rows:
                raise DataUnavailable(f"本地库没有 {day.isoformat()} 的日线截面")
        return [_row_of(row, tuple(anchors)) for row in rows]

    async def _live_quote_batch(self, codes: Sequence[str]) -> LiveScreenQuoteBatch | None:
        """全市场实时报价：进程内 10s 缓存 + single-flight，失败返回 None（回退日线）。"""
        if self._live_quotes is None:
            return None
        if self._cache_fresh():
            assert self._quote_cache is not None
            return self._quote_cache[1]
        async with self._quote_lock:
            if self._cache_fresh():
                assert self._quote_cache is not None
                return self._quote_cache[1]
            try:
                batch = await self._live_quotes(codes)
            except Exception as exc:  # noqa: BLE001 - 实时源失败只降级，不让读接口 500
                logger.warning("RS 实时报价获取失败，回退日线：%s", exc)
                return None
            self._quote_cache = (monotonic(), batch)
            return batch

    def _cache_fresh(self) -> bool:
        return (
            self._quote_ttl > 0
            and self._quote_cache is not None
            and monotonic() - self._quote_cache[0] < self._quote_ttl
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
        moment = to_cn(self._clock())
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
            calendar = await _calendar(session, market_day, max(wanted) + 2)
        live_day = realtime_session_day(moment, market_day)
        quote = (
            await self._live_index_quote(code, moment, live_day) if live_day is not None else None
        )
        anchors = _anchors_of(
            _live_calendar(calendar, live_day) if quote is not None else calendar, wanted
        )
        async with self._scope() as session:
            row = (
                await session.execute(
                    text(_index_closes_sql(anchors)),
                    {"code": code, "t": market_day, **_anchor_params(anchors)},
                )
            ).first()
        if row is None or row.close_now is None:
            return None
        if quote is not None:
            quote_as_of = to_cn(quote.as_of)
            return WindowClosesSnapshot(
                trade_date=quote_as_of.date(),
                anchors=anchors,
                rows=[
                    WindowCloses(
                        code=meta.code,
                        name=meta.name,
                        close_now=quote.price,
                        trade_date=quote_as_of.date(),
                        ingested_at=quote.ingested_at,
                        closes={
                            window: getattr(row, f"close_{i}", None)
                            for i, window in enumerate(anchors)
                        },
                    )
                ],
                realtime=True,
                as_of=quote_as_of,
            )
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

    async def _live_index_quote(
        self, code: str, moment: datetime, live_day: date | None
    ) -> IndexQuote | None:
        """指数基准的实时点位；拿不到/不新鲜返回 None（调用方回退 index_kline）。"""
        if self._live_index_quotes is None or live_day is None:
            return None
        defn = find_index(code)
        if defn is None:
            return None
        try:
            quotes = await self._live_index_quotes([defn.secid])
        except Exception as exc:  # noqa: BLE001 - 实时源失败只降级，不让读接口 500
            logger.warning("RS 指数实时报价获取失败（%s），回退日线：%s", code, exc)
            return None
        quote = quotes.get(defn.secid)
        if quote is None or quote.price is None or quote.price <= 0:
            return None
        as_of = to_cn(quote.as_of)
        if as_of.date() != live_day or not _fresh_enough(as_of, moment):
            return None
        return quote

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


def realtime_session_day(moment: datetime, market_day: date) -> date | None:
    """盘中实时截面的「今天」；不在连续竞价/非交易日/库里的日线更晚 → None（日线口径）。"""
    today = moment.date()
    if today < market_day:
        return None
    if not is_trading_day(today) or not is_continuous_trading(moment):
        return None
    return today


def _live_calendar(calendar: Sequence[date], live_day: date | None) -> Sequence[date]:
    """把当天补进交易日历：`calendar` 是「≤ 上一交易日」的降序日期。"""
    if live_day is None or not calendar or calendar[0] >= live_day:
        return calendar
    return [live_day, *calendar]


def _fresh_enough(as_of: datetime, moment: datetime) -> bool:
    """报价时点与墙钟相差不超过 TTL；未来时点（本机时钟回拨）同样不算新鲜。"""
    return abs(moment - as_of) <= REALTIME_MAX_AGE


def realtime_quote_as_of(
    batch: LiveScreenQuoteBatch, moment: datetime, live_day: date
) -> datetime | None:
    """整批报价能否当实时截面：页级失败 / 时点不在当天 / 超过 TTL → None（回退日线）。"""
    if batch.failed_batches > 0 or not batch.rows:
        return None
    stamps = [to_cn(row.as_of) for row in batch.rows if row.as_of is not None]
    if not stamps:
        return None
    as_of = max(stamps)
    if not _fresh_enough(as_of, moment) or as_of.date() != live_day:
        return None
    return as_of


def quote_coverage(rows: Sequence[WindowCloses], quotes: Mapping[str, LiveScreenQuote]) -> float:
    """当日截面里拿到有效实时价的比例。"""
    if not rows:
        return 0.0
    hit = sum(1 for row in rows if (quote := quotes.get(row.code)) is not None and quote.price > 0)
    return hit / len(rows)


def overlay_live_closes(
    rows: Sequence[WindowCloses],
    quotes: Mapping[str, LiveScreenQuote],
    live_day: date,
    moment: datetime,
) -> list[WindowCloses]:
    """`close_T` 换成实时价；没有实时价的停牌股保留最后一根日线并标 `stale`。"""
    out: list[WindowCloses] = []
    for row in rows:
        quote = quotes.get(row.code)
        if quote is None or quote.price <= 0:
            out.append(
                WindowCloses(
                    code=row.code,
                    name=row.name,
                    close_now=row.close_now,
                    trade_date=row.trade_date,
                    ingested_at=row.ingested_at,
                    closes=row.closes,
                    stale=True,
                )
            )
            continue
        out.append(
            WindowCloses(
                code=row.code,
                name=row.name,
                close_now=quote.price,
                trade_date=live_day,
                ingested_at=to_cn(quote.as_of) if quote.as_of is not None else moment,
                closes=row.closes,
            )
        )
    return out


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
