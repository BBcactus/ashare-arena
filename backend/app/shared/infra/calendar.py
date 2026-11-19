"""交易日历（docs/time-semantics.md §3「交易日对齐」）。

交易日来源：指数日线（`index_kline`）出现过的日期 = 交易日。
法定节假日 / 调休休市自然没有数据，**不手工维护节假日表**。

本模块是纯函数容器（无 IO）：从 DB 读出交易日日期后构造 `TradingCalendar`，
业务层一律用它回溯"昨日 / 前 N 日"，禁止 `datetime - timedelta(days=1)`。
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from app.shared.kernel.errors import DomainError


class NoTradingDayError(DomainError):
    """日历为空，或查询日期落在日历覆盖范围之外。"""

    code = "no_trading_day"
    http_status = 422


@dataclass(frozen=True, slots=True)
class TradingCalendar:
    """不可变交易日历，查询均为 O(log n)。"""

    days: tuple[date, ...]

    def __post_init__(self) -> None:
        ordered = tuple(sorted(set(self.days)))
        object.__setattr__(self, "days", ordered)

    @classmethod
    def from_dates(cls, dates: Iterable[date]) -> TradingCalendar:
        return cls(tuple(dates))

    @property
    def first(self) -> date:
        self._ensure_non_empty()
        return self.days[0]

    @property
    def last(self) -> date:
        self._ensure_non_empty()
        return self.days[-1]

    def _ensure_non_empty(self) -> None:
        if not self.days:
            raise NoTradingDayError("交易日历为空（尚未从 index_kline 初始化）")

    def is_trading_day(self, d: date) -> bool:
        self._ensure_non_empty()
        idx = bisect_left(self.days, d)
        return idx < len(self.days) and self.days[idx] == d

    def latest_on_or_before(self, d: date) -> date:
        """≤ d 的最近交易日；用于"截至某日看到什么"。"""
        self._ensure_non_empty()
        idx = bisect_right(self.days, d) - 1
        if idx < 0:
            raise NoTradingDayError(f"{d} 早于日历起点 {self.first}")
        return self.days[idx]

    def prev_trading_day(self, d: date) -> date:
        """严格早于 d 的最近交易日 —— 业务语义里的"昨日"。"""
        self._ensure_non_empty()
        idx = bisect_left(self.days, d) - 1
        if idx < 0:
            raise NoTradingDayError(f"{d} 之前没有交易日")
        return self.days[idx]

    def next_trading_day(self, d: date) -> date:
        """严格晚于 d 的最近交易日。"""
        self._ensure_non_empty()
        idx = bisect_right(self.days, d)
        if idx >= len(self.days):
            raise NoTradingDayError(f"{d} 之后没有交易日（日历需要更新）")
        return self.days[idx]

    def shift(self, d: date, n: int) -> date:
        """沿交易日历前后移动 n 个交易日（n 可负）；d 不在日历上时先归一到最近交易日。"""
        base = self.latest_on_or_before(d) if not self.is_trading_day(d) else d
        idx = bisect_left(self.days, base) + n
        if idx < 0 or idx >= len(self.days):
            raise NoTradingDayError(f"移动 {n} 个交易日后超出日历范围")
        return self.days[idx]

    def trading_days_between(self, start: date, end: date) -> list[date]:
        """[start, end] 闭区间内的全部交易日。"""
        if start > end:
            return []
        left = bisect_left(self.days, start)
        right = bisect_right(self.days, end)
        return list(self.days[left:right])

    def count_between(self, start: date, end: date) -> int:
        """[start, end] 闭区间内交易日数量。"""
        return len(self.trading_days_between(start, end))
