"""动态分析只读仓储：板块多日趋势 / 盘中轮动 / 题材验证 / 前向收益。

全部只读、单事务短查询，不写库、不打上游。缺失数据由用例写 gap，不在这里填 0。
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

#: 允许查询的池子表（表名不能参数化，用例只传常量，这里仍做白名单防误用）
_POOL_TABLES = {"zt_pool", "zb_pool"}


def _rows(result: Any) -> list[dict[str, Any]]:
    return [dict(row) for row in result.mappings().all()]


class DynamicAnalysisRepository:
    """动态分析读查询集合（只依赖同库既有表）。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------------ 板块维度
    async def sector_meta(self, kind: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT board_code, board_name, kind FROM sector_meta"
        params: dict[str, Any] = {}
        if kind is not None:
            sql += " WHERE kind = :kind"
            params["kind"] = kind
        sql += " ORDER BY board_code"
        return _rows(await self._session.execute(text(sql), params))

    async def sector_flow_dates(self, kind: str, limit: int) -> list[date]:
        rows = _rows(
            await self._session.execute(
                text(
                    "SELECT DISTINCT f.trade_date "
                    "FROM sector_flow_daily f "
                    "JOIN sector_meta m ON m.board_code = f.board_code AND m.kind = :kind "
                    "ORDER BY f.trade_date DESC LIMIT :limit"
                ),
                {"kind": kind, "limit": limit},
            )
        )
        return [row["trade_date"] for row in rows]

    async def sector_flow_rows(
        self, kind: str, since: date
    ) -> list[dict[str, Any]]:
        return _rows(
            await self._session.execute(
                text(
                    "SELECT f.board_code, f.trade_date, f.close, f.change_pct, "
                    "       f.main_net, f.main_pct "
                    "FROM sector_flow_daily f "
                    "JOIN sector_meta m ON m.board_code = f.board_code AND m.kind = :kind "
                    "WHERE f.trade_date >= :since AND f.close IS NOT NULL "
                    "ORDER BY f.trade_date ASC, f.board_code ASC"
                ),
                {"kind": kind, "since": since},
            )
        )

    async def sector_zt_counts(
        self, kind: str, since: date, *, until: date | None = None
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT m.board_code, z.trade_date, COUNT(DISTINCT z.code) AS zt_count "
            "FROM zt_pool z "
            "JOIN sector_member m ON m.code = z.code "
            "JOIN sector_meta s ON s.board_code = m.board_code AND s.kind = :kind "
            "WHERE z.trade_date >= :since"
        )
        params: dict[str, Any] = {"kind": kind, "since": since}
        if until is not None:
            sql += " AND z.trade_date <= :until"
            params["until"] = until
        sql += " GROUP BY m.board_code, z.trade_date"
        return _rows(await self._session.execute(text(sql), params))

    async def latest_tick_session(self) -> tuple[date, datetime] | None:
        row = (
            await self._session.execute(
                text(
                    "SELECT trade_date, MAX(captured_at) AS captured_at "
                    "FROM sector_flow_tick GROUP BY trade_date "
                    "ORDER BY trade_date DESC LIMIT 1"
                )
            )
        ).mappings().first()
        if not row or row["trade_date"] is None or row["captured_at"] is None:
            return None
        return row["trade_date"], row["captured_at"]

    async def sector_tick_provisional(
        self, kind: str, trade_date: date, captured_at: datetime
    ) -> list[dict[str, Any]]:
        return _rows(
            await self._session.execute(
                text(
                    "SELECT m.board_code, "
                    "       AVG(t.change_pct)::float AS change_pct, "
                    "       SUM(t.main_net)::float AS main_net, "
                    "       COUNT(*)::int AS member_count "
                    "FROM sector_flow_tick t "
                    "JOIN sector_member m ON m.code = t.code "
                    "JOIN sector_meta s ON s.board_code = m.board_code AND s.kind = :kind "
                    "WHERE t.trade_date = :trade_date AND t.captured_at = :captured_at "
                    "GROUP BY m.board_code"
                ),
                {"kind": kind, "trade_date": trade_date, "captured_at": captured_at},
            )
        )

    async def sector_leaders_from_tick(
        self, kind: str, trade_date: date, captured_at: datetime
    ) -> list[dict[str, Any]]:
        return _rows(
            await self._session.execute(
                text(
                    "SELECT DISTINCT ON (m.board_code) "
                    "       m.board_code, t.code, COALESCE(s.name, t.code) AS name, "
                    "       t.change_pct "
                    "FROM sector_flow_tick t "
                    "JOIN sector_member m ON m.code = t.code "
                    "JOIN sector_meta sm ON sm.board_code = m.board_code AND sm.kind = :kind "
                    "LEFT JOIN securities s ON s.code = t.code "
                    "WHERE t.trade_date = :trade_date AND t.captured_at = :captured_at "
                    "  AND t.change_pct IS NOT NULL "
                    "ORDER BY m.board_code, t.change_pct DESC, t.amount DESC NULLS LAST"
                ),
                {"kind": kind, "trade_date": trade_date, "captured_at": captured_at},
            )
        )

    async def sector_leaders_from_kline(
        self, kind: str, trade_date: date
    ) -> list[dict[str, Any]]:
        return _rows(
            await self._session.execute(
                text(
                    "SELECT DISTINCT ON (m.board_code) "
                    "       m.board_code, k.code, COALESCE(s.name, k.code) AS name, "
                    "       k.change_pct "
                    "FROM kline_daily k "
                    "JOIN sector_member m ON m.code = k.code "
                    "JOIN sector_meta sm ON sm.board_code = m.board_code AND sm.kind = :kind "
                    "LEFT JOIN securities s ON s.code = k.code "
                    "WHERE k.trade_date = :trade_date AND k.change_pct IS NOT NULL "
                    "ORDER BY m.board_code, k.change_pct DESC, k.amount DESC NULLS LAST"
                ),
                {"kind": kind, "trade_date": trade_date},
            )
        )

    # ------------------------------------------------------------------ 盘中轮动
    async def tick_day_captures(self, trade_date: date) -> list[datetime]:
        rows = _rows(
            await self._session.execute(
                text(
                    "SELECT DISTINCT captured_at FROM sector_flow_tick "
                    "WHERE trade_date = :trade_date ORDER BY captured_at ASC"
                ),
                {"trade_date": trade_date},
            )
        )
        return [row["captured_at"] for row in rows]

    async def sector_rotation_rows(
        self,
        kind: str,
        trade_date: date,
        start_at: datetime,
        end_at: datetime,
    ) -> list[dict[str, Any]]:
        return _rows(
            await self._session.execute(
                text(
                    "SELECT t.captured_at, m.board_code, "
                    "       AVG(t.change_pct)::float AS change_pct, "
                    "       SUM(t.main_net)::float AS main_net, "
                    "       COUNT(*)::int AS member_count "
                    "FROM sector_flow_tick t "
                    "JOIN sector_member m ON m.code = t.code "
                    "JOIN sector_meta sm ON sm.board_code = m.board_code AND sm.kind = :kind "
                    "WHERE t.trade_date = :trade_date "
                    "  AND t.captured_at >= :start_at AND t.captured_at <= :end_at "
                    "GROUP BY t.captured_at, m.board_code"
                ),
                {
                    "kind": kind,
                    "trade_date": trade_date,
                    "start_at": start_at,
                    "end_at": end_at,
                },
            )
        )

    # ------------------------------------------------------------------ 题材验证
    async def latest_theme_date(self) -> date | None:
        val = (
            await self._session.execute(text("SELECT MAX(trade_date) FROM theme_daily"))
        ).scalar()
        return val

    async def theme_dates_desc(self, limit: int) -> list[date]:
        rows = _rows(
            await self._session.execute(
                text(
                    "SELECT DISTINCT trade_date FROM theme_daily "
                    "ORDER BY trade_date DESC LIMIT :limit"
                ),
                {"limit": limit},
            )
        )
        return [row["trade_date"] for row in rows]

    async def theme_first_date(self) -> date | None:
        rows = _rows(
            await self._session.execute(
                text("SELECT MIN(trade_date) AS first_date FROM theme_daily")
            )
        )
        return rows[0]["first_date"] if rows else None

    async def theme_rows(
        self, start: date, end: date
    ) -> list[dict[str, Any]]:
        return _rows(
            await self._session.execute(
                text(
                    "SELECT trade_date, theme, zt_count, max_board, board_sum, codes "
                    "FROM theme_daily WHERE trade_date >= :start AND trade_date <= :end "
                    "ORDER BY trade_date ASC, zt_count DESC, theme ASC"
                ),
                {"start": start, "end": end},
            )
        )

    async def kline_rows_for_codes(
        self,
        codes: list[str],
        start: date,
        end: date,
    ) -> list[dict[str, Any]]:
        if not codes:
            return []
        stmt = text(
            "SELECT code, trade_date, open, high, low, close, change_pct "
            "FROM kline_daily WHERE code IN :codes "
            "AND trade_date >= :start AND trade_date <= :end "
            "ORDER BY code ASC, trade_date ASC"
        ).bindparams(bindparam("codes", expanding=True))
        return _rows(
            await self._session.execute(
                stmt, {"codes": codes, "start": start, "end": end}
            )
        )

    async def kline_dates_between(self, start: date, end: date) -> list[date]:
        rows = _rows(
            await self._session.execute(
                text(
                    "SELECT DISTINCT trade_date FROM kline_daily "
                    "WHERE trade_date >= :start AND trade_date <= :end "
                    "ORDER BY trade_date ASC"
                ),
                {"start": start, "end": end},
            )
        )
        return [row["trade_date"] for row in rows]

    async def pool_codes_between(
        self, pool: str, start: date, end: date
    ) -> list[dict[str, Any]]:
        if pool not in _POOL_TABLES:
            raise ValueError(f"unsupported pool table: {pool}")
        return _rows(
            await self._session.execute(
                text(
                    f"SELECT trade_date, code FROM {pool} "
                    "WHERE trade_date >= :start AND trade_date <= :end "
                    "ORDER BY trade_date ASC"
                ),
                {"start": start, "end": end},
            )
        )

    # ------------------------------------------------------------------ 前向收益
    async def forward_kline_rows(
        self, codes: list[str], start: date, end: date
    ) -> list[dict[str, Any]]:
        if not codes:
            return []
        stmt = text(
            "SELECT code, trade_date, close, change_pct "
            "FROM kline_daily WHERE code IN :codes "
            "AND trade_date >= :start AND trade_date <= :end "
            "ORDER BY code ASC, trade_date ASC"
        ).bindparams(bindparam("codes", expanding=True))
        return _rows(
            await self._session.execute(
                stmt, {"codes": codes, "start": start, "end": end}
            )
        )

    async def forward_sector_rows(
        self, codes: list[str], start: date, end: date
    ) -> list[dict[str, Any]]:
        if not codes:
            return []
        stmt = text(
            "SELECT board_code, trade_date, close, change_pct "
            "FROM sector_flow_daily WHERE board_code IN :codes "
            "AND trade_date >= :start AND trade_date <= :end "
            "AND close IS NOT NULL "
            "ORDER BY board_code ASC, trade_date ASC"
        ).bindparams(bindparam("codes", expanding=True))
        return _rows(
            await self._session.execute(
                stmt, {"codes": codes, "start": start, "end": end}
            )
        )

    async def forward_kline_dates(self, start: date, end: date) -> list[date]:
        rows = _rows(
            await self._session.execute(
                text(
                    "SELECT DISTINCT trade_date FROM kline_daily "
                    "WHERE trade_date >= :start AND trade_date <= :end "
                    "ORDER BY trade_date ASC"
                ),
                {"start": start, "end": end},
            )
        )
        return [row["trade_date"] for row in rows]

    async def forward_sector_dates(self, start: date, end: date) -> list[date]:
        rows = _rows(
            await self._session.execute(
                text(
                    "SELECT DISTINCT trade_date FROM sector_flow_daily "
                    "WHERE trade_date >= :start AND trade_date <= :end "
                    "AND close IS NOT NULL ORDER BY trade_date ASC"
                ),
                {"start": start, "end": end},
            )
        )
        return [row["trade_date"] for row in rows]

    # ------------------------------------------------------------------ watch 事实
    async def watch_ma_closes(
        self, codes: list[str], before_date: date
    ) -> list[dict[str, Any]]:
        """每只股票截至 before_date 之前最近 5 个交易日收盘价（旧→新）。"""
        if not codes:
            return []
        stmt = text(
            "SELECT code, trade_date, close FROM ("
            "  SELECT code, trade_date, close, "
            "         ROW_NUMBER() OVER (PARTITION BY code ORDER BY trade_date DESC) AS rn "
            "  FROM kline_daily "
            "  WHERE code IN :codes AND trade_date < :before_date AND close IS NOT NULL"
            ") s WHERE rn <= 5 ORDER BY code ASC, trade_date ASC"
        ).bindparams(bindparam("codes", expanding=True))
        return _rows(
            await self._session.execute(
                stmt, {"codes": codes, "before_date": before_date}
            )
        )

    async def watch_prev_limit_days(
        self, codes: list[str], day: date
    ) -> list[dict[str, Any]]:
        """最近一个早于 day 的涨停池交易日里，这些代码的连板高度。"""
        if not codes:
            return []
        stmt = text(
            "WITH prev AS ("
            "  SELECT MAX(trade_date) AS d FROM zt_pool WHERE trade_date < :day"
            ") "
            "SELECT z.code, z.limit_days FROM zt_pool z JOIN prev p ON z.trade_date = p.d "
            "WHERE z.code IN :codes"
        ).bindparams(bindparam("codes", expanding=True))
        return _rows(await self._session.execute(stmt, {"codes": codes, "day": day}))

    async def watch_sector_names(self, codes: list[str]) -> list[dict[str, Any]]:
        if not codes:
            return []
        stmt = text(
            "SELECT board_code, board_name FROM sector_meta WHERE board_code IN :codes"
        ).bindparams(bindparam("codes", expanding=True))
        return _rows(await self._session.execute(stmt, {"codes": codes}))

    async def watch_sector_captures(
        self, trade_date: date, as_of: datetime
    ) -> list[datetime]:
        return [
            row["captured_at"]
            for row in _rows(
                await self._session.execute(
                    text(
                        "SELECT DISTINCT captured_at FROM sector_flow_tick "
                        "WHERE trade_date = :d AND captured_at <= :as_of "
                        "ORDER BY captured_at DESC LIMIT 2"
                    ),
                    {"d": trade_date, "as_of": as_of},
                )
            )
        ]

    async def watch_sector_aggregate(
        self, codes: list[str], trade_date: date, captures: list[datetime]
    ) -> list[dict[str, Any]]:
        if not codes or not captures:
            return []
        stmt = text(
            "SELECT m.board_code, t.captured_at, "
            "       AVG(t.change_pct) AS change_pct, "
            "       SUM(t.main_net) AS main_net, SUM(t.amount) AS amount, "
            "       COUNT(*) AS member_count "
            "FROM sector_flow_tick t JOIN sector_member m ON m.code = t.code "
            "WHERE t.trade_date = :d AND t.captured_at IN :captures "
            "  AND m.board_code IN :codes "
            "GROUP BY m.board_code, t.captured_at"
        ).bindparams(
            bindparam("codes", expanding=True),
            bindparam("captures", expanding=True),
        )
        return _rows(
            await self._session.execute(
                stmt,
                {"d": trade_date, "captures": captures, "codes": codes},
            )
        )
