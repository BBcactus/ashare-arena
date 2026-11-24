"""回测内核（值对象 + 纯函数，零 IO）：市场快照 / 策略协议 / 基线策略 / 交易评估。

为什么放在 domain 层：回测是「用历史数据重放同一个决策循环」，正确性完全取决于
**决策时能看到什么数据**。防未来函数的闸门必须在纯函数里，不能靠调用方自觉：
`MarketSnapshot` 一旦构造成功，就不可能含有晚于 `trade_date` 的 bar（构造期抛
`FutureDataError`）；策略只能拿到快照、拿不到数据库句柄，所以「读到未来」在类型
层面就不成立。成交价（T+1 开盘）刻意**不放进快照**，由执行层单独查——策略即使
想偷看也没有入口。

口径来源：
- `docs/backtest-engine.md`（同链路重放 / 防未来函数 / 评估指标）；
- `docs/time-semantics.md`（T 日数据收盘后才最终，15:05 后涨停池才算数）；
- `docs/trading-rules-reference.md`（涨停价 = `round(昨收 × (1 ± pct), 2)`、费用口径）。

单位约定：价格/金额 `Decimal`（与库一致，避免浮点把涨停价判错），收益率 `float`
（只做统计，不进撮合）；成交量「股」、成交额「元」。
"""
from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

from app.shared.kernel.errors import DomainError, InvalidArgument
from app.shared.kernel.trading_rules import (
    ListingPosition,
    Side,
    calc_fee,
    is_st,
    limit_prices,
)

#: 判定「成交量单位异常」的 VWAP 偏离倍数。VWAP = 成交额 / 成交量，对拆股/分红
#: 免疫（两者同比例缩放），所以 VWAP 跳变只会来自成交量或成交额的单位/口径错误。
VWAP_ANOMALY_RATIO = Decimal(5)

#: 判断 VWAP 异常时用于取中位数的前置交易日数。
VWAP_BASELINE_DAYS = 5


class FutureDataError(DomainError):
    """快照里出现了晚于 `trade_date` 的行情——回测的致命错误，必须炸掉而不是静默丢弃。"""

    code = "future_data"
    http_status = 422


@dataclass(frozen=True, slots=True)
class Bar:
    """单票单日行情（不复权原价，`kline_daily` 口径）。"""

    code: str
    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    amount: Decimal | None
    change_pct: Decimal | None = None

    @property
    def vwap(self) -> Decimal | None:
        """成交均价 = 成交额 / 成交量（元/股）。成交额缺失时返回 None，**不当 0**。"""
        if self.amount is None or not self.volume:
            return None
        return self.amount / Decimal(self.volume)


@dataclass(frozen=True, slots=True)
class LimitPoolRow:
    """涨停池一行（T 日 15:05 后最终口径）。"""

    code: str
    name: str | None
    limit_days: int
    price: Decimal | None = None
    change_pct: Decimal | None = None
    seal_amount: Decimal = Decimal(0)
    break_count: int = 0
    sector: str | None = None
    zt_stat: str | None = None
    status: str | None = None
    first_limit_time: datetime | None = None


@dataclass(frozen=True, slots=True)
class EmotionState:
    """市场情绪（`emotion_daily` 口径，T 日收盘后计算）。"""

    zt_count: int
    zb_count: int
    dt_count: int
    max_board: int
    zb_rate: Decimal | None = None
    promote_rate: Decimal | None = None
    premium_avg: Decimal | None = None
    ladder: Mapping[str, int] = field(default_factory=dict)
    sentiment: str | None = None


@dataclass(frozen=True, slots=True)
class SectorStrength:
    """板块强度（`sector_daily` 口径：成交额占同 kind 的份额 + 涨跌家数）。"""

    board_code: str
    board_name: str
    kind: str
    amount: Decimal | None = None
    share: Decimal | None = None
    up_count: int | None = None
    down_count: int | None = None
    zt_count: int | None = None
    main_net: Decimal | None = None


def find_volume_anomalies(
    series: Sequence[Bar], *, ratio: Decimal = VWAP_ANOMALY_RATIO
) -> tuple[str, ...]:
    """找出「当日 VWAP 相对前 N 日中位数偏离超过 `ratio` 倍」的票。

    真实数据里出现过 `kline_daily.volume` 混入「手」单位的交易日（2026-11-20 全市场
    VWAP 从 ~13 元跳到 1155 元），当日「放量」类条件会全市场失效。这种 bar 不能当
    正常数据用，也不能当 0 用——由快照记进 `gaps`，策略跳过。
    """
    if len(series) < 2:
        return ()
    latest = series[-1]
    current = latest.vwap
    if current is None:
        return ()
    baseline = [
        bar.vwap
        for bar in series[-(VWAP_BASELINE_DAYS + 1) : -1]
        if bar.vwap is not None and bar.vwap > 0
    ]
    if len(baseline) < 2:
        return ()
    median = statistics.median(baseline)
    if median <= 0:
        return ()
    factor = current / median
    if factor > ratio or factor < 1 / ratio:
        return (latest.code,)
    return ()


@dataclass(frozen=True, slots=True)
class MarketSnapshot:
    """T 日决策所需的**全部且仅限** T 日已知信息。

    `bars` 每票按 `trade_date` 升序，末条必须等于 `trade_date`（停牌票当天没有 bar，
    自然就不在 `bars` 里）。构造期强制校验「无未来数据」，见模块 docstring。
    """

    trade_date: date
    bars: Mapping[str, tuple[Bar, ...]]
    universe: Mapping[str, str] = field(default_factory=dict)
    zt_pool: tuple[LimitPoolRow, ...] = ()
    emotion: EmotionState | None = None
    sectors: tuple[SectorStrength, ...] = ()
    #: 当日不可信的量价口径（如成交量单位错），策略据此跳过这些票。
    unreliable_volume: frozenset[str] = frozenset()
    #: 当日各票的上市位置（只装上市初期的少数票；缺省 = 有涨跌幅）。
    listing: Mapping[str, ListingPosition] = field(default_factory=dict)
    #: 数据缺口说明（缺数据写 gap，不当 0）。
    gaps: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for code, series in self.bars.items():
            previous: date | None = None
            for bar in series:
                if bar.code != code:
                    raise InvalidArgument(f"bar.code={bar.code} 与 bars 键 {code} 不一致")
                if bar.trade_date > self.trade_date:
                    raise FutureDataError(
                        f"快照 {self.trade_date} 含未来数据：{code} {bar.trade_date}"
                    )
                if previous is not None and bar.trade_date <= previous:
                    raise InvalidArgument(f"{code} 的行情未按交易日升序排列")
                previous = bar.trade_date
        object.__setattr__(self, "unreliable_volume", frozenset(self.unreliable_volume))
        object.__setattr__(self, "gaps", tuple(self.gaps))

    def series(self, code: str) -> tuple[Bar, ...]:
        return self.bars.get(code, ())

    def bar(self, code: str) -> Bar | None:
        """当日 bar；停牌（当天无数据）返回 None。"""
        series = self.bars.get(code)
        if not series or series[-1].trade_date != self.trade_date:
            return None
        return series[-1]

    def name(self, code: str) -> str:
        return self.universe.get(code, "")

    @property
    def limit_up_codes(self) -> tuple[str, ...]:
        return tuple(row.code for row in self.zt_pool)

    @property
    def max_board(self) -> int:
        """连板高度：优先用涨停池自己的 `limit_days`，池空才退回情绪表。"""
        pool_max = max((row.limit_days for row in self.zt_pool), default=0)
        if pool_max:
            return pool_max
        return self.emotion.max_board if self.emotion is not None else 0

    def summary(self) -> dict[str, object]:
        """把快照压成一行可读状态（脚本 `--show-snapshot` 与报告用）。"""
        emotion = self.emotion
        return {
            "trade_date": self.trade_date.isoformat(),
            "bars": len(self.bars),
            "limit_up": len(self.zt_pool),
            "max_board": self.max_board,
            "zt_count": emotion.zt_count if emotion else None,
            "zb_count": emotion.zb_count if emotion else None,
            "dt_count": emotion.dt_count if emotion else None,
            "zb_rate": str(emotion.zb_rate) if emotion and emotion.zb_rate is not None else None,
            "sentiment": emotion.sentiment if emotion else None,
            "top_sectors": [row.board_name for row in self.sectors[:5]],
            "unreliable_volume": len(self.unreliable_volume),
            "gaps": list(self.gaps),
        }


@dataclass(frozen=True, slots=True)
class BuyIntent:
    """策略输出：一个买入意图（不是成交）。执行层负责 T+1 开盘撮合。"""

    code: str
    score: float
    reason: str


@runtime_checkable
class Strategy(Protocol):
    """策略签名：**只**接受 T 日快照，返回买入意图（按 score 降序）。"""

    name: str

    def select(self, snapshot: MarketSnapshot) -> Sequence[BuyIntent]: ...


@dataclass(frozen=True, slots=True)
class Ma20VolumeBreakout:
    """基线策略：站上 20 日线 + 放量（当日量 ≥ 前 5 日均量 × 1.5）。

    为什么选它当第一条基线（而不是「打板确认」）：它是**日线口径里字段最全、最不
    依赖盘中数据**的一条——只用 OHLCV + 涨停价，任何一天都能算，回放结果可逐笔人工
    核对；而打板确认需要首封时间/封单额（`zt_pool` 只有 2026-10-16 起），且天然带
    「按涨停价成交」的乐观偏差。先有这条能验的基线，再谈更复杂的打法。

    纯规则、无参数拟合：窗口与阈值都是公开常识值，不在样本上调参。
    """

    name: str = "ma20_volume_breakout"
    ma_window: int = 20
    volume_window: int = 5
    volume_ratio: Decimal = Decimal("1.5")
    #: 流动性下限（成交额，元）。低于此值的票不参与，避免选到钉在量比上的僵尸股。
    min_amount: Decimal = Decimal(50000000)
    #: 最低股价（元），剔除面值附近的老千股。
    min_price: Decimal = Decimal(1)
    #: 单日最多持有只数（等权）。
    top_n: int = 5

    def params(self) -> dict[str, object]:
        return {
            "ma_window": self.ma_window,
            "volume_window": self.volume_window,
            "volume_ratio": str(self.volume_ratio),
            "min_amount": str(self.min_amount),
            "min_price": str(self.min_price),
            "top_n": self.top_n,
        }

    def _volume_ratio(self, series: Sequence[Bar]) -> Decimal | None:
        """当日量 / 前 N 日均量；历史不足返回 None。"""
        window = self.volume_window
        if len(series) < window + 1:
            return None
        base = series[-(window + 1) : -1]
        total = sum((bar.volume for bar in base), start=0)
        if total <= 0:
            return None
        average = Decimal(total) / Decimal(window)
        return Decimal(series[-1].volume) / average

    def select(self, snapshot: MarketSnapshot) -> Sequence[BuyIntent]:
        intents: list[BuyIntent] = []
        for code in snapshot.bars:
            series = snapshot.bars[code]
            bar = snapshot.bar(code)
            if bar is None or code in snapshot.unreliable_volume:
                continue
            name = snapshot.name(code)
            if is_st(name) or "退" in name:
                continue
            if bar.close < self.min_price:
                continue
            if bar.amount is None or bar.amount < self.min_amount:
                continue
            if len(series) < self.ma_window + 1:
                continue
            window = series[-self.ma_window :]
            ma = sum((item.close for item in window), start=Decimal(0)) / Decimal(self.ma_window)
            if bar.close <= ma:
                continue
            ratio = self._volume_ratio(series)
            if ratio is None or ratio < self.volume_ratio:
                continue
            # 当日涨停：收盘就是涨停价，买不到（不是「买得贵」而是根本无卖盘）。
            # 上市初期无涨跌幅的票没有涨停价，不能按涨停过滤。
            prev_close = series[-2].close
            position = snapshot.listing.get(code, ListingPosition())
            limit_up = limit_prices(
                prev_close,
                code,
                name,
                listing_trade_index=position.trade_index,
                listed_date=position.listed_date,
            ).up
            if limit_up is not None and bar.close >= limit_up:
                continue
            intents.append(
                BuyIntent(
                    code=code,
                    score=float(ratio),
                    reason=(
                        f"站上 MA{self.ma_window}（{bar.close} > {ma:.2f}）"
                        f"+ 放量 {ratio:.2f} 倍"
                    ),
                )
            )
        intents.sort(key=lambda item: (-item.score, item.code))
        return tuple(intents[: self.top_n])


@dataclass(frozen=True, slots=True)
class Trade:
    """一笔回测成交（T 收盘出信号 → T+1 开盘买 → T+2 开盘卖）。"""

    signal_date: date
    code: str
    name: str
    score: float
    entry_date: date
    entry_price: Decimal
    exit_date: date
    exit_price: Decimal
    gross_return: float
    net_return: float
    fee: Decimal
    reason: str = ""


def simulate_trade(
    *,
    signal_date: date,
    intent: BuyIntent,
    name: str,
    entry_date: date,
    entry_price: Decimal,
    exit_date: date,
    exit_price: Decimal,
    notional: Decimal = Decimal(100000),
) -> Trade:
    """按`notional` 名义本金算一笔交易的毛/净收益（净收益扣佣金+印花税+过户费）。"""
    if entry_price <= 0 or exit_price <= 0:
        raise InvalidArgument(f"{intent.code} 成交价必须为正：{entry_price} / {exit_price}")
    if exit_date <= entry_date:
        raise InvalidArgument(f"{intent.code} 卖出日 {exit_date} 必须晚于买入日 {entry_date}")
    shares = notional / entry_price
    buy_amount = entry_price * shares
    sell_amount = exit_price * shares
    fee = calc_fee(Side.BUY, buy_amount).total + calc_fee(Side.SELL, sell_amount).total
    gross = float(exit_price / entry_price - 1)
    net = float((sell_amount - buy_amount - fee) / buy_amount)
    return Trade(
        signal_date=signal_date,
        code=intent.code,
        name=name,
        score=intent.score,
        entry_date=entry_date,
        entry_price=entry_price,
        exit_date=exit_date,
        exit_price=exit_price,
        gross_return=gross,
        net_return=net,
        fee=fee,
        reason=intent.reason,
    )


def max_drawdown(equity: Sequence[float]) -> float:
    """最大回撤（负数，如 -0.12）。`equity` 为按日复利后的净值序列。"""
    peak = 0.0
    worst = 0.0
    for value in equity:
        peak = max(peak, value)
        if peak > 0:
            worst = min(worst, value / peak - 1)
    return worst


def compound(daily_returns: Iterable[float]) -> list[float]:
    """日收益序列 → 净值序列（起点 1.0，含每日末值）。"""
    equity = [1.0]
    for ret in daily_returns:
        equity.append(equity[-1] * (1 + ret))
    return equity


@dataclass(frozen=True, slots=True)
class BacktestReport:
    """回测结果：逐笔 + 按日等权组合的统计 + 数据缺口。

    统计口径（写进报告，避免各算各的）：
    - 单笔收益 = 卖出开盘价 / 买入开盘价 − 1（扣费后为 `net_return`）；
    - 组合日收益 = 当日各笔等权平均；净值 = 逐日复利；
    - 最大回撤基于组合净值；胜率按**扣费后**单笔收益 > 0 计。
    """

    strategy: str
    params: Mapping[str, object]
    start: date
    end: date
    trades: tuple[Trade, ...]
    daily_returns: tuple[tuple[date, float], ...] = ()
    benchmark_returns: tuple[tuple[date, float], ...] = ()
    skips: Mapping[str, int] = field(default_factory=dict)
    gaps: tuple[str, ...] = ()

    @property
    def count(self) -> int:
        return len(self.trades)

    @property
    def win_rate(self) -> float:
        if not self.trades:
            return 0.0
        return sum(1 for trade in self.trades if trade.net_return > 0) / len(self.trades)

    @property
    def avg_return(self) -> float:
        return statistics.fmean([t.net_return for t in self.trades]) if self.trades else 0.0

    @property
    def median_return(self) -> float:
        return statistics.median([t.net_return for t in self.trades]) if self.trades else 0.0

    @property
    def equity(self) -> list[float]:
        return compound(ret for _, ret in self.daily_returns)

    @property
    def cumulative_return(self) -> float:
        return self.equity[-1] - 1

    @property
    def drawdown(self) -> float:
        return max_drawdown(self.equity)

    @property
    def benchmark_cumulative_return(self) -> float:
        if not self.benchmark_returns:
            return 0.0
        return compound(ret for _, ret in self.benchmark_returns)[-1] - 1

    def summary(self) -> dict[str, object]:
        """统计口径逐条落地（报告与 `--json` 共用，禁止两处各算一遍）。"""
        return {
            "strategy": self.strategy,
            "params": dict(self.params),
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "trading_days": len(self.daily_returns),
            "trades": self.count,
            "win_rate": round(self.win_rate, 4),
            "avg_return": round(self.avg_return, 6),
            "median_return": round(self.median_return, 6),
            "cumulative_return": round(self.cumulative_return, 6),
            "max_drawdown": round(self.drawdown, 6),
            "benchmark_cumulative_return": round(self.benchmark_cumulative_return, 6),
            "benchmark_avg_return": (
                round(statistics.fmean([r for _, r in self.benchmark_returns]), 6)
                if self.benchmark_returns
                else 0.0
            ),
            "excess_avg_return": (
                round(self.avg_return - statistics.fmean([r for _, r in self.benchmark_returns]), 6)
                if self.benchmark_returns
                else 0.0
            ),
            "skips": dict(self.skips),
            "gaps": list(self.gaps),
        }
