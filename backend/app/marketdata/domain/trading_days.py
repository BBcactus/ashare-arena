"""A股交易日判定（纯函数、同步、零 IO）。

为什么需要它：`TradingCalendar` 从指数日线倒推交易日，而**今天这根日线在开盘前不存在**，
于是「今天不是交易日」，quote-snapshot / auction-snapshot / mandate-baseline 会在交易时段里
空转并缓存 1 小时。`is_continuous_trading` 又只看时分不看星期，周日 09:33 也会判成连续竞价。

所以「今天是不是交易日」必须有一个**不依赖「今天的数据已存在」**的独立判据：
工作日 + 不在休市表里。历史日期仍以指数日线（`TradingCalendar`）为权威数据。

数据文件：`app/marketdata/infrastructure/holidays.json`（只列工作日休市的日子，周末由
`weekday()` 判定）。每年国务院公告后更新该文件；纯函数在 import 时读一次，之后无 IO。
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

_HOLIDAYS_FILE = (
    Path(__file__).resolve().parents[1] / "infrastructure" / "holidays.json"
)


def _load_holidays() -> frozenset[date]:
    """读取休市表；`_note` / `_source` 这类非年份键跳过。"""
    payload = json.loads(_HOLIDAYS_FILE.read_text(encoding="utf-8"))
    days: set[date] = set()
    for key, values in payload.items():
        if not key.isdigit():
            continue
        days.update(date.fromisoformat(str(value)) for value in values)
    return frozenset(days)


#: 全部休市日（跨年份合并，查询 O(1)）
HOLIDAYS: frozenset[date] = _load_holidays()


def is_trading_day(day: date) -> bool:
    """工作日且不在休市表里 —— 不查库、不联网、不 await。"""
    if day.weekday() >= 5:  # 5=周六, 6=周日
        return False
    return day not in HOLIDAYS
