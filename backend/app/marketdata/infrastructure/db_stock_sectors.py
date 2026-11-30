"""个股所属板块只读适配器（item 349）：概念归属 + 板块热度。

读路径不持有长事务：每次调用开一个短 session，复用 `SqlSyncRepository.stock_boards`
里的 SQL（`sector_member` join `sector_meta` + `sector_daily` 最新成交额）。
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from app.marketdata.infrastructure.sync_repository import SqlSyncRepository

RepoScope = Callable[[], AbstractAsyncContextManager[object]]


class DbStockSectorAdapter:
    """`StockSectorPort` 的读库实现（只读，不开写事务）。"""

    def __init__(self, scope: RepoScope) -> None:
        self._scope = scope

    async def stock_boards(self, code: str, *, kind: str | None = None) -> list[dict]:
        async with self._scope() as session:
            return await SqlSyncRepository(session).stock_boards(code, kind=kind)
