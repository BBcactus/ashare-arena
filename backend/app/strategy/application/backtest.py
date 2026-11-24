"""回测用例：还原历史快照 + 按交易日重放策略 + 出统计（**只读，不写库**）。

三层分工，别混：
- `app/strategy/domain/backtest.py`：纯函数与值对象（快照 / 策略 / 开销 / 统计）；
- 本模块：把库里的行映射成快照，按交易日历重放，查 T+1/T+2 开盘价成交；
- `scripts/backtest_baseline.py`：命令行入口。

**防未来函数是结构性的**：策略只能拿到 `MarketSnapshot`（不含任何 > T 的 bar），
成交价由本模块在**策略返回之后**单独查——策略拿不到执行价，也就没有「用 T+2 价格
决定 T 日买什么」的入口。另外 `MarketSnapshot.__post_init__` 会拒绝任何晚于
`trade_date` 的 bar，`MarketReplay.load` 的 SQL 也上界到 `max(dates)`，两道闸。
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketdata.infrastructure.models import (
    EmotionDaily,
    IndexKline,
    KlineDaily,
    SectorDaily,
    Security,
    ZtPool,
)
from app.shared.infra.calendar import NoTradingDayError, TradingCalendar
from app.shared.kernel.trading_rules import ListingPosition, limit_prices
from app.strategy.domain.backtest import (
    BacktestReport,
    Bar,
    BuyIntent,
    EmotionState,
    FutureDataError,
    LimitPoolRow,
    MarketSnapshot,
    SectorStrength,
    Strategy,
    Trade,
    find_volume_anomalies,
    simulate_trade,
)

#: 每票回看多少根日线。MA20 需要 20 根、放量窗口 5 根、VWAP 基线 5 根，留 30 足够。
DEFAULT_HISTORY = 30

#: 板块强度取前几名（按成交额占同 kind 的份额）。
SECTOR_TOP_N = 10

#: 每笔的名义本金（元）。手续费有「最低 5 元佣金」，必须有名义金额才谈得上有意义。
DEFAULT_NOTIONAL = Decimal(100000)


@dataclass(frozen=True, slots=True)
class ReplayData:
    """一次回放要用到的全部只读数据。"""

    calendar: TradingCalendar
    snapshots: Mapping[date, MarketSnapshot]
    #: 执行价：日期 → {代码: 开盘价}。**只给执行层用**，不进快照。
    opens: Mapping[date, Mapping[str, Decimal]]
    #: 上市日：执行层用它算 T+1 的上市位置（上市初期无涨跌幅时没有一字板）。
    listed_dates: Mapping[str, date | None] = field(default_factory=dict)


class MarketReplay:
    """从 `kline_daily` / `zt_pool` / `emotion_daily` / `sector_daily` 还原历史快照。"""

    def __init__(
        self,
        session: AsyncSession,
        *,
        history: int = DEFAULT_HISTORY,
        sector_top_n: int = SECTOR_TOP_N,
    ) -> None:
        self._session = session
        self._history = max(history, 2)
        self._sector_top_n = sector_top_n

    async def calendar(self) -> TradingCalendar:
        """历史交易日 = 指数日线出现过的日期（`docs/time-semantics.md` §3）。"""
        rows = (
            await self._session.execute(
                select(IndexKline.trade_date).distinct().order_by(IndexKline.trade_date)
            )
        ).scalars()
        return TradingCalendar.from_dates(rows)

    @staticmethod
    def _validate(calendar: TradingCalendar, trade_dates: Sequence[date]) -> None:
        if not calendar.days:
            raise NoTradingDayError("交易日历为空（index_kline 尚未初始化）")
        last = calendar.last
        for trade_date in trade_dates:
            if trade_date > last:
                raise FutureDataError(
                    f"{trade_date} 晚于行情最后一天 {last}：回测不能用未来数据"
                    "（未来日期必须报错，不能静默当成没有信号）"
                )
            if trade_date not in set(calendar.days):
                raise NoTradingDayError(f"{trade_date} 不是交易日")

    async def load(self, trade_dates: Sequence[date]) -> ReplayData:
        """加载 `trade_dates` 每天的快照 + 前后各一天的执行价（只读）。"""
        calendar = await self.calendar()
        ordered = sorted(set(trade_dates))
        if not ordered:
            raise NoTradingDayError("没有要回放的交易日")
        self._validate(calendar, ordered)

        first_index = calendar.days.index(ordered[0])
        window_start = calendar.days[max(0, first_index - self._history)]
        window_end = ordered[-1]

        series_by_code = await self._load_bars(window_start, window_end)
        universe = await self._load_names()
        listed_dates = await self._load_listed_dates()
        pool_by_date = await self._load_zt_pool(ordered)
        emotion_by_date = await self._load_emotion(ordered)
        sectors_by_date = await self._load_sectors(ordered)
        opens = await self._load_opens(self._execution_dates(calendar, ordered))

        # 上市位置只在「上市头几个交易日」用得上：按日预算，超过窗口的不放进快照。
        listing_by_date: dict[date, dict[str, ListingPosition]] = {}
        for trade_date in ordered:
            items: dict[str, ListingPosition] = {}
            for code, listed in listed_dates.items():
                if listed is None:
                    continue
                index = calendar.trade_index_since(listed, trade_date)
                if index is not None and index <= 5:
                    items[code] = ListingPosition(trade_index=index, listed_date=listed)
            listing_by_date[trade_date] = items

        snapshots: dict[date, MarketSnapshot] = {}
        cursor: dict[str, int] = defaultdict(int)
        for trade_date in ordered:
            bars: dict[str, tuple[Bar, ...]] = {}
            unreliable: set[str] = set()
            for code, series in series_by_code.items():
                index = cursor[code]
                # 严格 ≤ T：策略永远看不到 T+1 及以后的 bar。
                while index < len(series) and series[index].trade_date <= trade_date:
                    index += 1
                cursor[code] = index
                window = series[max(0, index - self._history) : index]
                if not window:
                    continue
                bars[code] = tuple(window)
                if find_volume_anomalies(window):
                    unreliable.add(code)

            pool = pool_by_date.get(trade_date, ())
            emotion = emotion_by_date.get(trade_date)
            gaps: list[str] = []
            if unreliable:
                gaps.append(
                    f"{trade_date}: {len(unreliable)} 只票的成交量口径异常"
                    "（VWAP 偏离前 5 日中位数 5 倍以上），已跳过，不当作 0"
                )
            if not pool:
                gaps.append(f"{trade_date}: 涨停池无数据（zt_pool 未采集或当日无涨停）")
            if emotion is None:
                gaps.append(f"{trade_date}: 情绪指标缺失（emotion_daily 未计算）")
            snapshots[trade_date] = MarketSnapshot(
                trade_date=trade_date,
                bars=bars,
                universe=universe,
                zt_pool=pool,
                emotion=emotion,
                sectors=sectors_by_date.get(trade_date, ()),
                unreliable_volume=frozenset(unreliable),
                listing=listing_by_date[trade_date],
                gaps=tuple(gaps),
            )
        return ReplayData(
            calendar=calendar,
            snapshots=snapshots,
            opens=opens,
            listed_dates=listed_dates,
        )

    async def _load_listed_dates(self) -> dict[str, date | None]:
        """上市日：`securities.listed_date` 优先；为空（新股主数据未导入）用日线首日兜底。

        两条都拿不到的代码保持 `None`——回测里按「有涨跌幅」处理，不把未知当首日。
        """
        rows = (await self._session.execute(select(Security.code, Security.listed_date))).all()
        listed: dict[str, date | None] = {code: value for code, value in rows}
        missing = [code for code, value in listed.items() if value is None]
        if missing:
            first = await self._session.execute(
                select(KlineDaily.code, func.min(KlineDaily.trade_date))
                .where(KlineDaily.code.in_(missing))
                .group_by(KlineDaily.code)
            )
            for code, first_date in first.all():
                listed[code] = first_date
        return listed

    async def _load_names(self) -> dict[str, str]:
        rows = (await self._session.execute(select(Security.code, Security.name))).all()
        return {code: name or "" for code, name in rows}

    def _execution_dates(
        self, calendar: TradingCalendar, trade_dates: Sequence[date]
    ) -> list[date]:
        """所有可能用到的成交日（T+1 / T+2），窗口末端可能不存在。"""
        wanted: set[date] = set()
        for trade_date in trade_dates:
            for step in (1, 2):
                try:
                    wanted.add(calendar.shift(trade_date, step))
                except NoTradingDayError:
                    continue
        return sorted(wanted)

    async def _load_bars(self, start: date, end: date) -> dict[str, list[Bar]]:
        rows = (
            await self._session.execute(
                select(
                    KlineDaily.code,
                    KlineDaily.trade_date,
                    KlineDaily.open,
                    KlineDaily.high,
                    KlineDaily.low,
                    KlineDaily.close,
                    KlineDaily.volume,
                    KlineDaily.amount,
                    KlineDaily.change_pct,
                )
                .where(KlineDaily.trade_date >= start, KlineDaily.trade_date <= end)
                .order_by(KlineDaily.code, KlineDaily.trade_date)
            )
        ).all()
        grouped: dict[str, list[Bar]] = defaultdict(list)
        for code, trade_date, op, high, low, close, volume, amount, change_pct in rows:
            grouped[code].append(
                Bar(
                    code=code,
                    trade_date=trade_date,
                    open=op,
                    high=high,
                    low=low,
                    close=close,
                    volume=volume,
                    amount=amount,
                    change_pct=change_pct,
                )
            )
        return grouped

    async def _load_opens(self, dates: Sequence[date]) -> dict[date, dict[str, Decimal]]:
        if not dates:
            return {}
        rows = (
            await self._session.execute(
                select(KlineDaily.trade_date, KlineDaily.code, KlineDaily.open).where(
                    KlineDaily.trade_date.in_(dates)
                )
            )
        ).all()
        opens: dict[date, dict[str, Decimal]] = defaultdict(dict)
        for trade_date, code, op in rows:
            opens[trade_date][code] = op
        return dict(opens)

    async def _load_zt_pool(
        self, dates: Sequence[date]
    ) -> dict[date, tuple[LimitPoolRow, ...]]:
        rows = (
            await self._session.execute(
                select(
                    ZtPool.trade_date,
                    ZtPool.code,
                    ZtPool.name,
                    ZtPool.limit_days,
                    ZtPool.price,
                    ZtPool.change_pct,
                    ZtPool.seal_amount,
                    ZtPool.break_count,
                    ZtPool.sector,
                    ZtPool.zt_stat,
                    ZtPool.status,
                    ZtPool.first_limit_time,
                )
                .where(ZtPool.trade_date.in_(dates))
                .order_by(ZtPool.trade_date, ZtPool.limit_days.desc(), ZtPool.code)
            )
        ).all()
        grouped: dict[date, list[LimitPoolRow]] = defaultdict(list)
        for row in rows:
            grouped[row[0]].append(
                LimitPoolRow(
                    code=row[1],
                    name=row[2],
                    limit_days=row[3],
                    price=row[4],
                    change_pct=row[5],
                    seal_amount=row[6] or Decimal(0),
                    break_count=row[7] or 0,
                    sector=row[8],
                    zt_stat=row[9],
                    status=row[10],
                    first_limit_time=row[11],
                )
            )
        return {key: tuple(value) for key, value in grouped.items()}

    async def _load_emotion(self, dates: Sequence[date]) -> dict[date, EmotionState]:
        rows = (
            await self._session.execute(
                select(EmotionDaily).where(EmotionDaily.trade_date.in_(dates))
            )
        ).scalars()
        return {
            row.trade_date: EmotionState(
                zt_count=row.zt_count,
                zb_count=row.zb_count,
                dt_count=row.dt_count,
                max_board=row.max_board,
                zb_rate=row.zb_rate,
                promote_rate=row.promote_rate,
                premium_avg=row.premium_avg,
                ladder=dict(row.ladder or {}),
                sentiment=row.sentiment,
            )
            for row in rows
        }

    async def _load_sectors(self, dates: Sequence[date]) -> dict[date, tuple[SectorStrength, ...]]:
        rows = (
            await self._session.execute(
                select(
                    SectorDaily.trade_date,
                    SectorDaily.board_code,
                    SectorDaily.board_name,
                    SectorDaily.kind,
                    SectorDaily.amount,
                    SectorDaily.share,
                    SectorDaily.up_count,
                    SectorDaily.down_count,
                    SectorDaily.zt_count,
                    SectorDaily.main_net,
                ).where(
                    SectorDaily.trade_date.in_(dates),
                    SectorDaily.kind == "industry",
                )
            )
        ).all()
        grouped: dict[date, list[SectorStrength]] = defaultdict(list)
        for row in rows:
            grouped[row[0]].append(
                SectorStrength(
                    board_code=row[1],
                    board_name=row[2],
                    kind=row[3],
                    amount=row[4],
                    share=row[5],
                    up_count=row[6],
                    down_count=row[7],
                    zt_count=row[8],
                    main_net=row[9],
                )
            )
        return {
            key: tuple(
                sorted(
                    value,
                    key=lambda item: (
                        -(item.share or Decimal(0)),
                        -(item.amount or Decimal(0)),
                        item.board_code,
                    ),
                )[: self._sector_top_n]
            )
            for key, value in grouped.items()
        }


def _shift(calendar: TradingCalendar, trade_date: date, step: int) -> date | None:
    """沿交易日历平移；越过端点返回 None（窗口末端算不出成交日）。"""
    try:
        return calendar.shift(trade_date, step)
    except NoTradingDayError:
        return None


def _benchmark(
    opens_entry: Mapping[str, Decimal], opens_exit: Mapping[str, Decimal]
) -> float | None:
    """等权基准：全市场「T+1 开盘买、T+2 开盘卖」的平均收益。"""
    returns = [
        float(opens_exit[code] / price - 1)
        for code, price in opens_entry.items()
        if price and price > 0 and opens_exit.get(code, Decimal(0)) > 0
    ]
    return sum(returns) / len(returns) if returns else None


def _position(data: ReplayData, code: str, trade_date: date) -> ListingPosition:
    """执行日用到的上市位置（T+1 与 T 的上市序号可能跨过窗口边界，必须按执行日算）。"""
    listed = data.listed_dates.get(code)
    if listed is None:
        return ListingPosition()
    index = data.calendar.trade_index_since(listed, trade_date)
    return ListingPosition(trade_index=index, listed_date=listed)


def _execute(
    *,
    snapshot: MarketSnapshot,
    intent: BuyIntent,
    entry_date: date,
    exit_date: date,
    entry_price: Decimal | None,
    exit_price: Decimal | None,
    notional: Decimal,
    skips: dict[str, int],
    position: ListingPosition,
) -> Trade | None:
    """T+1 开盘买 → T+2 开盘卖；买不进的（停牌 / 一字板）记进 `skips` 而不是丢掉。"""
    if entry_price is None or exit_price is None:
        skips["停牌（T+1/T+2 无行情）"] = skips.get("停牌（T+1/T+2 无行情）", 0) + 1
        return None
    if entry_price <= 0 or exit_price <= 0:
        skips["成交价非正"] = skips.get("成交价非正", 0) + 1
        return None
    bar = snapshot.bar(intent.code)
    if bar is None:  # 理论上不可能：策略只对当日有 bar 的票出信号
        skips["当日无行情"] = skips.get("当日无行情", 0) + 1
        return None
    limit_up = limit_prices(
        bar.close,
        intent.code,
        snapshot.name(intent.code),
        listing_trade_index=position.trade_index,
        listed_date=position.listed_date,
    ).up
    # 上市初期无涨跌幅：没有涨停价，也就不存在「一字板买不进」
    if limit_up is not None and entry_price >= limit_up:
        # 一字板：开盘即涨停，买不进去。这不是费用问题，是没有卖盘。
        key = "T+1 一字涨停（买不进）"
        skips[key] = skips.get(key, 0) + 1
        return None
    return simulate_trade(
        signal_date=snapshot.trade_date,
        intent=intent,
        name=snapshot.name(intent.code),
        entry_date=entry_date,
        entry_price=entry_price,
        exit_date=exit_date,
        exit_price=exit_price,
        notional=notional,
    )


def replay_strategy(
    data: ReplayData,
    strategy: Strategy,
    *,
    notional: Decimal = DEFAULT_NOTIONAL,
) -> BacktestReport:
    """按交易日重放策略并结算（纯计算，不碰数据库）。

    每个信号日等权持有至多 `strategy.top_n` 只，T+1 开盘买、T+2 开盘卖，
    组合日收益 = 当日各笔等权平均。
    """
    trades: list[Trade] = []
    skips: dict[str, int] = defaultdict(int)
    daily: list[tuple[date, float]] = []
    benchmark: list[tuple[date, float]] = []
    gaps: list[str] = []

    for trade_date in sorted(data.snapshots):
        snapshot = data.snapshots[trade_date]
        gaps.extend(snapshot.gaps)
        intents = strategy.select(snapshot)
        entry_date = _shift(data.calendar, trade_date, 1)
        exit_date = _shift(data.calendar, trade_date, 2)
        if entry_date is None or exit_date is None:
            skips["窗口末端无 T+1/T+2 交易日，无法结算"] += len(intents)
            continue

        opens_entry = data.opens.get(entry_date, {})
        opens_exit = data.opens.get(exit_date, {})
        day_returns: list[float] = []
        for intent in intents:
            trade = _execute(
                snapshot=snapshot,
                intent=intent,
                entry_date=entry_date,
                exit_date=exit_date,
                entry_price=opens_entry.get(intent.code),
                exit_price=opens_exit.get(intent.code),
                notional=notional,
                skips=skips,
                position=_position(data, intent.code, entry_date),
            )
            if trade is not None:
                trades.append(trade)
                day_returns.append(trade.net_return)
        if day_returns:
            daily.append((trade_date, sum(day_returns) / len(day_returns)))
        bench = _benchmark(opens_entry, opens_exit)
        if bench is not None:
            benchmark.append((trade_date, bench))

    params = getattr(strategy, "params", None)
    return BacktestReport(
        strategy=strategy.name,
        params=dict(params()) if callable(params) else {},
        start=min(data.snapshots),
        end=max(data.snapshots),
        trades=tuple(trades),
        daily_returns=tuple(daily),
        benchmark_returns=tuple(benchmark),
        skips=dict(skips),
        gaps=tuple(dict.fromkeys(gaps)),
    )


__all__ = [
    "DEFAULT_HISTORY",
    "DEFAULT_NOTIONAL",
    "MarketReplay",
    "ReplayData",
    "replay_strategy",
]
