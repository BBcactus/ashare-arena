"""快照类数据的「交易日 / 时点」解析（涨停池、龙虎榜共用）。

规则（docs/time-semantics.md）：
- 涨停池：盘前（09:15 前）=昨日最终；盘中=截至当前（可炸板）；15:05 后=当日最终。
- 龙虎榜：盘后当晚才陆续发布（通常 19:20 后才稳定），盘中看昨日。
- "昨日" 必须走交易日历，**禁止 `-1 day`**。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time

from app.marketdata.domain.ports import TradingCalendarPort
from app.shared.kernel.errors import DomainError, InvalidArgument
from app.shared.kernel.time import PRE_MARKET_END, combine_cn, now_cn, trade_date_of


@dataclass(frozen=True, slots=True)
class TradeDateResolution:
    trade_date: date
    is_final: bool
    notes: tuple[str, ...] = ()


async def resolve_trade_date(
    calendar: TradingCalendarPort | None,
    *,
    ready_at: time,
    label: str,
    explicit: date | None = None,
    now: datetime | None = None,
    intraday: bool = False,
) -> TradeDateResolution:
    """解析目标交易日；非交易日 / 未来日期抛 `InvalidArgument`。

    `intraday=True` 表示这类数据**盘中就有当日快照**（涨停/炸板/跌停池），
    未到定格时点也返回今天并标 `is_final=False`；龙虎榜这类一天一版的榜单保持
    「未发布就回上一交易日」。
    """
    current = now_cn() if now is None else now
    today = trade_date_of(current)
    ready_moment = combine_cn(today, ready_at)

    if explicit is not None:
        if explicit > today:
            raise InvalidArgument(f"{label} 日期不能是未来：{explicit}")
        cal = await _try_calendar(calendar)
        if cal is not None and not _is_trading_day(cal, explicit):
            raise InvalidArgument(f"{explicit} 不是交易日")
        is_final = explicit < today or current >= ready_moment
        notes = ()
        if explicit == today and not is_final:
            notes = (f"{label}盘中数据，{ready_at.strftime('%H:%M')} 前非当日最终",)
        return TradeDateResolution(explicit, is_final, notes)

    cal = await _try_calendar(calendar)
    if cal is None:
        # 日历不可用时退回自然日，但必须让调用方看见这个证据缺口
        return TradeDateResolution(
            today,
            current >= ready_moment,
            (f"交易日历不可用，按自然日 {today} 处理",),
        )

    if _is_trading_day(cal, today) and current >= ready_moment:
        return TradeDateResolution(today, True)

    # 盘前（09:15 之前）当日还没有盘口，必须回到上一交易日的最终数据
    if intraday and _is_trading_day(cal, today) and current.timetz().replace(tzinfo=None) >= PRE_MARKET_END:
        return TradeDateResolution(
            today,
            False,
            (f"{label}盘中快照，{ready_at.strftime('%H:%M')} 后定格",),
        )

    try:
        previous = cal.prev_trading_day(today)
    except DomainError as exc:
        raise InvalidArgument(f"{label} 找不到 {today} 之前的交易日：{exc}") from exc
    return TradeDateResolution(
        previous,
        True,
        (f"{label}当日数据 {ready_at.strftime('%H:%M')} 后才有，返回上一交易日 {previous}",),
    )


async def _try_calendar(
    calendar: TradingCalendarPort | None,
):
    if calendar is None:
        return None
    try:
        return await calendar.get_calendar()
    except DomainError:
        return None


def _is_trading_day(calendar, day: date) -> bool:
    try:
        return calendar.is_trading_day(day)
    except DomainError:
        return False
