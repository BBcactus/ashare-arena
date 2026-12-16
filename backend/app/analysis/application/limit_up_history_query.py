"""近 N 个已结束交易日涨停事实的只读查询用例（analysis 域）。

选股与买入前复核都调这里：同一个 `as_of`、窗口天数、口径，得到同一结论。
本用例只装配「交易日历 + 市场事实 + 纯判断」，不写库、不改规则、不授权交易。

窗口不按自然日算：从 `as_of` 往前逐个取交易日（`marketdata.domain.trading_days`），
所以周末、节假日不会占窗口，也不会被误当成「缺数据」。盘中当天还没收盘，即使
`as_of` 已设成下一交易日，当天也不进窗口。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol

from app.analysis.domain.limit_up_history import (
    DEFAULT_WINDOW_DAYS,
    MAX_WINDOW_DAYS,
    MIN_WINDOW_DAYS,
    MODE_SEAL,
    MODES,
    STATUS_COMPLETE_NO_HIT,
    STATUS_HIT,
    STATUS_UNKNOWN,
    DayFact,
    LimitUpHistoryResult,
    evaluate_limit_up_history,
)
from app.marketdata.domain.trading_days import is_estimated, previous_trading_day
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import (
    KLINE_READY,
    MARKET_CLOSE,
    is_locked,
    now_cn,
    snapshot_as_of,
    to_cn,
)

EVIDENCE = (
    "近N个已结束交易日=按交易日历取 as_of 之前最近 N 个已收盘交易日（不含 as_of，"
    "盘中当天不算，周末/节假日不占窗口）；收盘封板取 zt_pool，触板未封取 zb_pool，"
    "不重算涨跌停价；无命中时须窗口内每个交易日都有可判定记录"
    "（日线/封板/触板/已知停牌）才判 complete_no_hit，缺数据记 unknown 不补 0；"
    "已知停牌不算命中也不算 unknown；命中是正证据，不因别日未知被推翻"
)

#: 一次批量查询的标的上限：与筛选单页/持仓规模同量级，防止一条 SQL 的 IN 列表过长。
MAX_CODES = 500


def _invalid(message: str, **detail: Any) -> InvalidArgument:
    return InvalidArgument(
        message, code="invalid_argument.limit_up_history", detail=detail
    )


@dataclass(frozen=True, slots=True)
class LimitUpHistoryFacts:
    """一次批量读到的窗口事实。

    `facts` 可以缺日期（调用方按 unknown 处理）；`listed_dates` 缺 code 表示
    证券主数据里没有这只票。
    """

    facts: Mapping[str, Mapping[date, DayFact]]
    listed_dates: Mapping[str, date | None]


class LimitUpHistoryPort(Protocol):
    """读窗口事实的 port；实现见 infrastructure/limit_up_history_repository.py。"""

    async def load(
        self, codes: Sequence[str], dates: Sequence[date]
    ) -> LimitUpHistoryFacts: ...


@dataclass(frozen=True, slots=True)
class LimitUpHistoryRequest:
    codes: tuple[str, ...]
    as_of: date
    window_days: int = DEFAULT_WINDOW_DAYS
    mode: str = MODE_SEAL
    min_times: int = 1


def _normalize_codes(raw: Sequence[str]) -> tuple[str, ...]:
    codes: list[str] = []
    for chunk in raw:
        for code in str(chunk).split(","):
            cleaned = code.strip()
            if cleaned and cleaned not in codes:
                codes.append(cleaned)
    if not codes:
        raise _invalid("codes 不能为空")
    if len(codes) > MAX_CODES:
        raise _invalid(f"一次最多查询 {MAX_CODES} 只票", count=len(codes))
    return tuple(codes)


def trading_days_before(day: date, count: int) -> tuple[date, ...]:
    """`day` 之前最近 `count` 个交易日，升序；不含 `day` 当天。

    纯日历函数，不判断当天是否已经收盘；要「已结束交易日」请用
    `completed_trading_days_before`。
    """
    if not MIN_WINDOW_DAYS <= count <= MAX_WINDOW_DAYS:
        raise _invalid(
            f"窗口天数必须在 {MIN_WINDOW_DAYS}..{MAX_WINDOW_DAYS}", days=count
        )
    days: list[date] = []
    cursor = day
    for _ in range(count):
        cursor = previous_trading_day(cursor)
        days.append(cursor)
    days.reverse()
    return tuple(days)


def completed_trading_days_before(
    day: date, count: int, *, now: datetime
) -> tuple[date, ...]:
    """`day` 之前最近 `count` 个**已收盘**交易日，升序。

    盘中把 `as_of` 设成下一交易日（盘后为明日筛选）时，当天还没收盘，不能算
    「已结束交易日」，窗口右端要退到上一交易日；`as_of` 当天本身也永远不含。
    """
    if not MIN_WINDOW_DAYS <= count <= MAX_WINDOW_DAYS:
        raise _invalid(
            f"窗口天数必须在 {MIN_WINDOW_DAYS}..{MAX_WINDOW_DAYS}", days=count
        )
    current = to_cn(now)
    days: list[date] = []
    cursor = day
    while len(days) < count:
        cursor = previous_trading_day(cursor)
        if is_locked(cursor, now=current, ready_at=MARKET_CLOSE):
            days.append(cursor)
    days.reverse()
    return tuple(days)


class EvaluateLimitUpHistory:
    """批量判断「近 N 个已结束交易日内是否有涨停事实」。"""

    def __init__(
        self,
        market: LimitUpHistoryPort,
        *,
        now: Callable[[], datetime] = now_cn,
    ) -> None:
        self._market = market
        self._now = now

    async def execute(self, request: LimitUpHistoryRequest) -> ToolResult:
        codes = _normalize_codes(request.codes)
        if request.window_days < MIN_WINDOW_DAYS or request.window_days > MAX_WINDOW_DAYS:
            raise _invalid(
                f"window_days 必须在 {MIN_WINDOW_DAYS}..{MAX_WINDOW_DAYS}",
                window_days=request.window_days,
            )
        if request.mode not in MODES:
            raise _invalid(f"mode 必须是 {MODES}", mode=request.mode)
        if not 1 <= request.min_times <= request.window_days:
            raise _invalid(
                "min_times 必须在 1..window_days",
                min_times=request.min_times,
                window_days=request.window_days,
            )

        now = to_cn(self._now())
        dates = completed_trading_days_before(request.as_of, request.window_days, now=now)
        loaded = await self._market.load(codes, dates)

        results: list[LimitUpHistoryResult] = []
        for code in codes:
            results.append(
                evaluate_limit_up_history(
                    code=code,
                    as_of=request.as_of,
                    dates=dates,
                    facts=loaded.facts.get(code, {}),
                    listed_date=loaded.listed_dates.get(code),
                    mode=request.mode,
                    min_times=request.min_times,
                )
            )

        counts = {
            STATUS_HIT: 0,
            STATUS_COMPLETE_NO_HIT: 0,
            STATUS_UNKNOWN: 0,
        }
        for result in results:
            counts[result.status] += 1
        unknown_count = counts[STATUS_UNKNOWN]

        gap: str | None = None
        if unknown_count == len(results):
            gap = "全部标的窗口资料不足或上市不足；unknown 不等于没有涨停"
        elif unknown_count:
            gap = (
                f"{unknown_count}/{len(results)} 个标的窗口资料不足"
                "（见 items[].gap）；unknown 不等于没有涨停"
            )

        try:
            as_of_dt = snapshot_as_of(dates[-1], KLINE_READY, now=now)
        except ValueError:
            # 防御：窗口右端只可能是已收盘交易日；真出现未来日期也不伪造收盘时点。
            as_of_dt = now

        fact = {
            "as_of": request.as_of.isoformat(),
            "window": {
                "start": dates[0].isoformat(),
                "end": dates[-1].isoformat(),
                "days": len(dates),
            },
            "mode": request.mode,
            "min_times": request.min_times,
            "calendar_estimated": any(is_estimated(day) for day in dates),
            "counts": counts,
            "items": [result.to_payload() for result in results],
        }
        return ToolResult(
            fact=fact,
            gap=gap,
            evidence=EVIDENCE,
            as_of=as_of_dt,
        )
