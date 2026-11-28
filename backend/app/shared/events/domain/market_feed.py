"""Per-agent market bulletin settings and Shanghai session boundaries."""

from datetime import datetime

from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import to_cn

MARKET_FEED = "market.minute"
DEFAULT_MODULES = ["indexes", "pools", "breadth"]
MODULES = {*DEFAULT_MODULES, "overseas", "news"}
WINDOWS = ((555, 565), (570, 690), (780, 900))


def session_window(moment: datetime) -> tuple[int, int] | None:
    local = to_cn(moment)
    minute = local.hour * 60 + local.minute
    return next(((start, end) for start, end in WINDOWS if start <= minute <= end), None)


def slot_due(moment: datetime, interval: int) -> bool:
    window = session_window(moment)
    if not window:
        return False
    local = to_cn(moment)
    minute = local.hour * 60 + local.minute
    start, end = window
    return minute > start and (minute == end or (minute - start) % interval == 0)


def same_window(slot: datetime, now: datetime) -> bool:
    return (
        to_cn(slot).date() == to_cn(now).date()
        and session_window(slot) is not None
        and session_window(slot) == session_window(now)
    )


def feed_settings(budget: dict) -> dict:
    raw = budget.get("market_feed", {})
    if not isinstance(raw, dict) or raw.keys() - {"minutes", "modules"}:
        raise InvalidArgument("实时行情配置无效")
    minutes = raw.get("minutes", 1)
    modules = raw.get("modules", DEFAULT_MODULES)
    if type(minutes) is not int or not 1 <= minutes <= 120:
        raise InvalidArgument("行情间隔须为 1 至 120 分钟")
    if (
        not isinstance(modules, list)
        or not modules
        or any(not isinstance(key, str) or key not in MODULES for key in modules)
    ):
        raise InvalidArgument("请至少选择一个有效的行情模块")
    return {"minutes": minutes, "modules": list(dict.fromkeys(modules))}
