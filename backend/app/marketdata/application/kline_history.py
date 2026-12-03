"""个股与指数共用的全历史盘中合并及收盘状态投影。"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal

from app.marketdata.domain.models import Kline
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CONTINUOUS_AM_START, KLINE_READY, MARKET_CLOSE, to_beijing_iso

logger = logging.getLogger(__name__)


async def history_with_current_day(
    bars: list[Kline],
    *,
    full_history: bool,
    moment: datetime,
    load_recent: Callable[[], Awaitable[list[Kline]]],
    adjust: str = "none",
) -> tuple[list[dict], str | None]:
    """历史来自本地；盘中取同复权口径的最近两根，只替换当天，不回写日终表。"""
    gap = None
    if (
        full_history
        and is_trading_day(moment.date())
        and CONTINUOUS_AM_START <= moment.time() < KLINE_READY
    ):
        try:
            recent = await load_recent()
            current = next(
                (bar for bar in reversed(recent) if bar.trade_date == moment.date()), None
            )
            if current is None:
                raise DataUnavailable("上游尚未返回当天日线")
            if not (
                0
                < current.low
                <= min(current.open, current.close)
                <= max(current.open, current.close)
                <= current.high
            ):
                raise DataUnavailable("当天日线价格范围无效")
            if adjust != "none":
                # 复权因子可能在除权当天改变。不能直接拼接旧历史与新基准的当天线。
                previous = {bar.trade_date: bar for bar in bars if bar.trade_date < moment.date()}
                overlaps = [
                    (previous[bar.trade_date], bar) for bar in recent if bar.trade_date in previous
                ]
                if previous and not overlaps:
                    raise DataUnavailable("缺少重叠日线，无法核对复权基准")
                if any(
                    abs(getattr(old, field) - getattr(new, field)) > Decimal("0.011")
                    for old, new in overlaps
                    for field in ("open", "high", "low", "close")
                ):
                    raise DataUnavailable("历史与当天的复权基准不一致，等待历史复权更新")
            by_day = {bar.trade_date: bar for bar in bars}
            by_day[current.trade_date] = current
            bars = [by_day[day] for day in sorted(by_day)]
        except DataUnavailable as exc:
            logger.warning("全历史叠加当日线失败 code=%s: %s", bars[-1].code, exc)
            gap = f"当天日线暂不可用：{exc}"
    payloads = [bar.to_payload() for bar in bars]
    for bar, payload in zip(bars, payloads, strict=True):
        payload["is_final"] = bar.trade_date < moment.date() or (
            bar.trade_date == moment.date() and moment.time() >= MARKET_CLOSE
        )
        if not payload["is_final"] and bar.as_of > moment:
            payload["as_of"] = to_beijing_iso(min(moment, bar.ingested_at))
    return payloads, gap
