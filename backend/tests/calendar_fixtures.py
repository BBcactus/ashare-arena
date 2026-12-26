"""交易日历替身：`SettleContest` 结算末日校验的测试依赖。

`FakeCalendarPort` 返回预置日历（按 `TradingCalendar` 的真实契约：`get_calendar()` /
`refresh()` 都是异步、返回冻结日历）。`UnavailableCalendarPort` 模拟「日历取不到」，
用于 fail-closed 用例（端口抛错 → `settlement.calendar_unavailable`）。

注意 `TradingCalendar.is_trading_day(d)` 的语义：`d < today` 走日历成员判定（历史），
`d >= today` 走离线休市表。测试里的结算日通常是 `now_cn().date() - 1`（历史），
所以预置日历里有没有那天直接决定 expected。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import date

from app.shared.infra.calendar import TradingCalendar
from app.shared.kernel.time import REFLECT_AT, combine_cn, now_cn, trade_date_of


class FakeCalendarPort:
    """预置交易日历端口：完全按 `TradingCalendarPort` 的两方法契约实现。"""

    def __init__(self, days: Iterable[date] = ()) -> None:
        self._calendar = TradingCalendar.from_dates(days)
        self.calls = 0

    async def get_calendar(self) -> TradingCalendar:
        self.calls += 1
        return self._calendar

    async def refresh(self) -> TradingCalendar:
        self.calls += 1
        return self._calendar


class UnavailableCalendarPort:
    """日历取不到（数据库/指数日线故障）：`get_calendar()` 直接抛错。"""

    def __init__(self, message: str = "index_kline unavailable") -> None:
        self._message = message

    async def get_calendar(self) -> TradingCalendar:
        raise RuntimeError(self._message)

    async def refresh(self) -> TradingCalendar:
        raise RuntimeError(self._message)


class BlockingCalendarPort:
    """`get_calendar()` 先发 started、再等 release —— 用于证明日历 IO 在赛事行锁之外。

    结算任务进入日历取数时 `started` 置位；测试另一条连接对赛事行
    `SELECT ... FOR UPDATE NOWAIT` 能拿到锁，即说明 `FOR UPDATE` 尚未持有。
    """

    def __init__(self, days: Iterable[date]) -> None:
        self._calendar = TradingCalendar.from_dates(days)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def get_calendar(self) -> TradingCalendar:
        self.started.set()
        await self.release.wait()
        return self._calendar

    async def refresh(self) -> TradingCalendar:
        return self._calendar


def close_round_gate() -> dict:
    """收盘作业闸门（评审 F-A5）的测试放行 kwargs：假装「今天是交易日且墙钟已到收盘口径」。

    闸门默认按真实墙钟与离线休市表生效：DB 测试的 CI 任何时刻（凌晨/周末）都可能跑，
    而这些用例锚定 `trade_date_of(now_cn())` 造数、考察的是名次/快照/事件逻辑而非日历。
    不注入放行参数它们会随星期与时刻随机变红。闸门自身行为在
    test_contest_a2_mech_db.py（休市日/盘中/调度续跑三例）单独钉死。
    """
    return {
        "moment": combine_cn(trade_date_of(now_cn()), REFLECT_AT),
        "is_trading_day": lambda day: True,
    }
