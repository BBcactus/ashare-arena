"""选股 REST 路由的依赖装配：给 `ScreenQuery` 注入盘中快照/交易日历端口。

`live=true` 的盘中选股复用进程内 `marketdata.get_live_screen_quotes`（带 10s
TTL 缓存 + single-flight）与 `marketdata.calendar`；未装配时应用层明确报
`screen.live.unavailable`，不回退到数据库冒充盘中口径。
"""
from __future__ import annotations

from collections.abc import Sequence

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.application.screen_query import LimitUpConstraint, ScreenQuery
from app.analysis.infrastructure.limit_up_history_repository import SqlLimitUpHistoryMarket
from app.analysis.infrastructure.screen_repository import SqlScreenMarket


def screen_query_for_request(
    request: Request,
    session: AsyncSession,
    *,
    constraints: Sequence[LimitUpConstraint] = (),
) -> ScreenQuery:
    """构造一次选股用例；所有 REST 入口共用，避免 live 依赖只在某个路由丢失。"""
    state = getattr(getattr(request, "app", None), "state", None)
    marketdata = getattr(state, "marketdata", None) if state is not None else None
    live_quotes = getattr(marketdata, "get_live_screen_quotes", None) if marketdata is not None else None
    calendar = getattr(marketdata, "calendar", None) if marketdata is not None else None
    return ScreenQuery(
        SqlScreenMarket(session),
        limit_up_history=SqlLimitUpHistoryMarket(session),
        constraints=constraints,
        live_quotes=live_quotes,
        calendar=calendar,
    )


__all__ = ["screen_query_for_request"]
