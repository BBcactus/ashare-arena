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
from datetime import date, timedelta
from pathlib import Path
from typing import Any

_HOLIDAYS_FILE = (
    Path(__file__).resolve().parents[1] / "infrastructure" / "holidays.json"
)

#: 休市表最少要有多少个休市日才算「这一年排完了」（A股一年 15–20 天，取保守下界）
MIN_HOLIDAYS_PER_YEAR = 10


def _load_payload() -> dict[str, Any]:
    return json.loads(_HOLIDAYS_FILE.read_text(encoding="utf-8"))


def _load_holidays() -> frozenset[date]:
    """读取休市表；`_note` / `_source` 这类非年份键跳过。"""
    days: set[date] = set()
    for key, values in _load_payload().items():
        if not key.isdigit():
            continue
        days.update(date.fromisoformat(str(value)) for value in values)
    return frozenset(days)


#: 全部休市日（跨年份合并，查询 O(1)）
HOLIDAYS: frozenset[date] = _load_holidays()

#: 表里已排的年份（升序）
HOLIDAY_YEARS: tuple[int, ...] = tuple(
    sorted(int(key) for key in _load_payload() if key.isdigit())
)

#: 预估年份：国务院公告还没发布，按主要节日估的日期。当年还在预估 = 必须核对。
ESTIMATED_YEARS: frozenset[int] = frozenset(
    int(year) for year in _load_payload().get("_estimated_years", [])
)


def is_trading_day(day: date) -> bool:
    """工作日且不在休市表里 —— 不查库、不联网、不 await。"""
    if day.weekday() >= 5:  # 5=周六, 6=周日
        return False
    return day not in HOLIDAYS


#: 休市表覆盖到哪一年为止。2027 是按主要节日**预估**的（见 holidays.json 的 `_note`），
#: 2028 起根本没有表——这两年往后只能按「周一至周五」兜底，必须让调用方知道这是猜的。
ESTIMATED_FROM_YEAR = 2027


def is_estimated(day: date) -> bool:
    """这一天的交易日判定是否只是预估（超出权威休市表覆盖范围）。"""
    return day.year >= ESTIMATED_FROM_YEAR


#: 倒推上一交易日最多回看多少天。春节 + 周末连休也不到 15 天，30 天是安全余量。
MAX_LOOKBACK_DAYS = 30


def previous_trading_day(day: date) -> date:
    """`day` 之前最近的一个交易日（严格早于 `day`，不含当天）。

    日历要拿 D 日和「上一交易日」比权益，而合约里「昨日」不能用 `-1 day`（`docs/time-semantics.md`）。
    这里只认休市表 + 周末，不查库：连休最多十来天，回看 30 天足够；找不到说明休市表坏了，直接报错
    比默默返回 0 强。
    """
    cursor = day - timedelta(days=1)
    for _ in range(MAX_LOOKBACK_DAYS):
        if is_trading_day(cursor):
            return cursor
        cursor -= timedelta(days=1)
    raise ValueError(f"{day.isoformat()} 往前 {MAX_LOOKBACK_DAYS} 天找不到交易日：休市表可能有错")


def day_flags(start: date, end: date) -> list[tuple[date, bool, bool]]:
    """`[start, end]` 每个自然日的 `(日期, 是否交易日, 是否预估)`。

    为什么不复用 `TradingCalendar.trading_days_between`：那是从**历史日线**倒推的，
    未来日期还没有日线，永远返回空——日历页要看的是「未来几天排了什么」，只能按休市表自迭代。
    """
    if end < start:
        return []
    flags: list[tuple[date, bool, bool]] = []
    day = start
    while day <= end:
        flags.append((day, is_trading_day(day), is_estimated(day)))
        day += timedelta(days=1)
    return flags


def validate_holidays(payload: dict[str, Any] | None = None) -> list[str]:
    """休市表结构与口径校验，返回 error 文案（空列表 = 通过）。

    校验的是「表的写法」而不是「日期对不对」——日期对不对只有国务院公告能证明，
    那部分靠 `holiday_issues()` 的预估年份提醒和人工核对。
    """
    payload = _load_payload() if payload is None else payload
    errors: list[str] = []
    year_keys = [key for key in payload if not key.startswith("_")]
    if not year_keys:
        errors.append("休市表没有任何年份键")
    seen: dict[date, str] = {}
    for key in year_keys:
        if not (len(key) == 4 and key.isdigit()):
            errors.append(f"年份键 {key!r} 不是四位数字")
            continue
        year = int(key)
        values = payload[key]
        if not isinstance(values, list):
            errors.append(f"{key}: 值必须是日期数组")
            continue
        if len(values) < MIN_HOLIDAYS_PER_YEAR:
            errors.append(f"{key}: 只有 {len(values)} 天休市，少于 {MIN_HOLIDAYS_PER_YEAR} 天，像没排完")
        for raw in values:
            try:
                day = date.fromisoformat(str(raw))
            except ValueError:
                errors.append(f"{key}: {raw!r} 不是 YYYY-MM-DD")
                continue
            if day.isoformat() != str(raw):
                errors.append(f"{key}: {raw!r} 不是规范写法（应为 {day.isoformat()}）")
            if day.year != year:
                errors.append(f"{key}: {day.isoformat()} 的年份与键不符")
            if day.weekday() >= 5:
                errors.append(
                    f"{day.isoformat()} 是周末：休市表只列工作日休市"
                    "（调休上班的周六同样不开市，不必列）"
                )
            if day in seen:
                errors.append(f"{day.isoformat()} 重复出现在 {seen[day]} 与 {key}")
            seen[day] = key
    for year in ESTIMATED_YEARS:
        if year not in {int(key) for key in year_keys if key.isdigit()}:
            errors.append(f"_estimated_years 里的 {year} 不在年份键里（拼写错误？）")
    return errors


def holiday_issues(today: date) -> tuple[list[str], list[str]]:
    """休市表的 (errors, warnings)：error 阻塞合并，warning 进 CI 日志提醒更新。

    覆盖范围口径：**当年 + 下一年**都必须在表里。国务院一般 11 月发布次年安排，
    所以 11 月起缺下一年表就是 warning；当年还在用预估表则是 error——那会直接
    让交易日判错（把休市日当交易日跑采集/下单）。
    """
    errors = validate_holidays()
    warnings: list[str] = []
    for year in (today.year, today.year + 1):
        if year in HOLIDAY_YEARS:
            continue
        message = (
            f"{year} 年休市表缺失：国务院公告发布后按公告补进 "
            f"{_HOLIDAYS_FILE.name}（当年 + 下一年都必须有）"
        )
        (errors if year == today.year else warnings).append(message)
    if today.year in ESTIMATED_YEARS:
        errors.append(
            f"{today.year} 年休市表仍是预估（公告未发布）：公告出来后必须逐日核对，"
            "否则休市日会被当成交易日"
        )
    elif today.year + 1 in ESTIMATED_YEARS:
        warnings.append(
            f"{today.year + 1} 年休市表是预估：公告发布后逐日核对，并从 "
            f"{_HOLIDAYS_FILE.name} 的 _estimated_years 里移除"
        )
    return errors, warnings
