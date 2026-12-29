"""`quote_tick` / `quote_book` 的落库仓储。

语义：**只插不改**。两张表是 append-only 的行情事实流，同一 `(code, ts)` 重复采集
（进程重启、补跑、同一秒内多轮）直接 `ON CONFLICT DO NOTHING` 丢掉，避免把同一时点
的行情反复刷 `ingested_at`、也避免覆盖已有事实。

`ingested_at` 交给数据库 `now()`（列默认值），与其它采集表口径一致。

每次 `save_ticks` / `save_books` 都在 SAVEPOINT 内执行：单批写入失败只回滚
该 savepoint，不污染调用方共享 `AsyncSession` 的事务（3 秒流在同一 session 里
连续写 tick+book，且失败后要能继续写/提交下一批）。
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketdata.domain.quote_partitions import partition_day_of
from app.marketdata.domain.snapshot import BookRow, TickRow
from app.marketdata.infrastructure.models import QuoteBook, QuoteTick
from app.marketdata.infrastructure.quote_partitions import ensure_quote_partitions

# 单条 INSERT 的行数上限：200 只 tick / 50 只 book 远小于它，保留分块只为将来放开上限
_CHUNK = 500


def _chunks(rows: Sequence[dict], size: int = _CHUNK):
    for start in range(0, len(rows), size):
        yield rows[start : start + size]


class SqlQuoteSnapshotRepository:
    """快照落库（事务由调用方的 `session_scope` 控制）。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save_ticks(self, rows: Sequence[TickRow]) -> int:
        if not rows:
            return 0
        async with self._session.begin_nested():
            # 分区表没有 DEFAULT 兜底：先保证本批 ts 落在的上海自然日分区存在。
            await ensure_quote_partitions(
                self._session, "quote_tick", {partition_day_of(row.ts) for row in rows}
            )
            values = [
                {
                    "code": row.code,
                    "ts": row.ts,
                    "price": row.price,
                    "change_pct": row.change_pct,
                    "volume": row.volume,
                    "amount": row.amount,
                    "etl_error": row.etl_error,
                    "source": row.source,
                }
                for row in rows
            ]
            total = 0
            for chunk in _chunks(values):
                stmt = (
                    insert(QuoteTick)
                    .values(chunk)
                    .on_conflict_do_nothing(index_elements=["code", "ts"])
                )
                total += (await self._session.execute(stmt)).rowcount or 0
            return total

    async def save_books(self, rows: Sequence[BookRow]) -> int:
        if not rows:
            return 0
        async with self._session.begin_nested():
            await ensure_quote_partitions(
                self._session, "quote_book", {partition_day_of(row.ts) for row in rows}
            )
            values = [_book_values(row) for row in rows]
            total = 0
            for chunk in _chunks(values):
                stmt = (
                    insert(QuoteBook)
                    .values(chunk)
                    .on_conflict_do_nothing(index_elements=["code", "ts"])
                )
                total += (await self._session.execute(stmt)).rowcount or 0
            return total


def _book_values(row: BookRow) -> dict:
    """五档列全量展开：缺档写 NULL，不写 0 冒充「该档价格为零」。"""
    values: dict = {"code": row.code, "ts": row.ts, "source": row.source}
    for side, levels in (("ask", row.asks), ("bid", row.bids)):
        for index in range(5):
            level = levels[index] if index < len(levels) else None
            values[f"{side}{index + 1}_price"] = level.price if level is not None else None
            values[f"{side}{index + 1}_vol"] = level.qty if level is not None else None
    return values
