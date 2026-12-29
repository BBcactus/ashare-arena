"""交易日历查询（agent 能力）：`GET /api/v1/market/calendar`。

回答两类问题：
- 某一天是不是交易日（含未来日期）；
- 一个区间里哪些天开市、哪些天休市、休什么节。

数据源与 `/market/session`、用户端 `/calendar` 是同一份：纯函数
`marketdata/domain/trading_days`（工作日 + `holidays.json` 休市表）。
**不是**新数据源，也不碰用户端 `/calendar` 的 JWT 聚合（笔记/计划/议程/盈亏）。

预估年份（`ESTIMATED_FROM_YEAR` 起）的休市表是猜的：`estimated=true` 的日期，
「开不开市」只是估算，按项目铁律给 `trading_calendar.estimated` gap，HTTP 仍 200。
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from app.marketdata.domain.trading_days import (
    ESTIMATED_FROM_YEAR,
    day_flags,
    holiday_name,
    next_trading_day,
    previous_trading_day,
)
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import now_cn, to_cn

#: 与用户端 `/calendar` 的月视图上限保持一致：一次最多看两个月。
MAX_CALENDAR_DAYS = 62

#: 与 `/market/session`、用户端 `/calendar` 同码：交易日判定只是预估。
GAP_TRADING_CALENDAR_ESTIMATED = "trading_calendar.estimated"

WEEKDAY_LABELS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

EVIDENCE = (
    "交易日=marketdata/infrastructure/holidays.json（工作日排除休市日，周末休市）；"
    "节日名=holidays.json 的 _names（可选增强）；"
    f"{ESTIMATED_FROM_YEAR} 起休市表为预估，estimated=true 表示判定只是估算"
)

#: 预估 gap 最多点名前几个日期，避免长区间把整句话撑爆。
_MAX_NAMED_ESTIMATED_DAYS = 3


class GetTradingCalendar:
    """组装交易日历响应；`clock` 只为测试注入固定时刻，生产默认 `now_cn`。"""

    def __init__(self, clock: Callable[[], datetime] = now_cn) -> None:
        self._clock = clock

    async def execute(
        self,
        *,
        trade_date: date | None = None,
        start: date | None = None,
        end: date | None = None,
    ) -> ToolResult:
        moment = to_cn(self._clock())
        today = moment.date()
        if trade_date is not None and (start is not None or end is not None):
            raise InvalidArgument("trade_date 与 start/end 不能同时传")
        single = trade_date is not None or (start is None and end is None)
        start = trade_date or start or today
        end = trade_date or end or start
        if end < start:
            raise InvalidArgument("end 不能早于 start")
        span = (end - start).days + 1
        if span > MAX_CALENDAR_DAYS:
            raise InvalidArgument(f"区间最多 {MAX_CALENDAR_DAYS} 天（本次 {span} 天）")

        flags = day_flags(start, end)
        days: list[dict[str, Any]] = [
            {
                "date": day.isoformat(),
                "weekday": day.isoweekday(),
                "weekday_label": WEEKDAY_LABELS[day.weekday()],
                "is_trading_day": is_trading,
                "estimated": estimated,
                "holiday": holiday_name(day),
            }
            for day, is_trading, estimated in flags
        ]
        fact: dict[str, Any] = {
            "today": today.isoformat(),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "span_days": span,
            "trading_day_count": sum(1 for _, is_trading, _ in flags if is_trading),
            "days": days,
            "previous_trading_day": previous_trading_day(start).isoformat(),
            "next_trading_day": next_trading_day(end).isoformat(),
        }
        if single:
            # 单日查询把结论提到顶层，agent 不用再从 days[0] 里翻。
            day, is_trading, estimated = flags[0]
            fact.update(
                {
                    "date": day.isoformat(),
                    "is_trading_day": is_trading,
                    "estimated": estimated,
                    "holiday": holiday_name(day),
                }
            )

        estimated_days = [item["date"] for item in days if item["estimated"]]
        gap = None
        if estimated_days:
            named = ", ".join(estimated_days[:_MAX_NAMED_ESTIMATED_DAYS])
            tail = " 等" if len(estimated_days) > _MAX_NAMED_ESTIMATED_DAYS else ""
            gap = (
                f"{GAP_TRADING_CALENDAR_ESTIMATED}：{named}{tail} 超出权威休市表范围，"
                "按工作日预估（别把「是否开市」当权威）"
            )
        return ToolResult(fact=fact, gap=gap, evidence=EVIDENCE, as_of=moment)
