"""盘面历史聚合：情绪趋势 / 资金面（两融北向）/ 题材榜 / 外盘 / 龙虎榜资金面。

这些数据全部来自本地库（历史数据由 `scripts/import_from_longtou.py` 搬入），
不依赖上游，因此盘前盘后都能稳定返回；缺数据写 gap 而不是填 0。
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from app.shared.kernel.result import ToolResult, jsonable
from app.shared.kernel.time import now_utc

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

OVERSEAS_LABELS = {
    "100.DJIA": "道琼斯",
    "100.NDX": "纳指100",
    "100.SPX": "标普500",
    "100.HSI": "恒生指数",
    "100.N225": "日经225",
    "100.KS11": "韩国综合",
    "100.GDAXI": "德国DAX",
    "100.UDI": "美元指数",
    "101.GC00Y": "COMEX黄金",
}


class GetBoardHistory:
    """一次取回盘面页需要的全部历史侧数据（前端 1 个请求，避免瀑布）。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self, *, days: int = 30) -> ToolResult:
        gaps: list[str] = []
        evidence: list[str] = []
        async with self._repo_scope() as repo:
            emotion = await repo.list_emotion(days=days)  # type: ignore[attr-defined]
            margin = await repo.latest_margin()  # type: ignore[attr-defined]
            themes = await repo.list_theme_daily(limit=12)  # type: ignore[attr-defined]
            overseas = await repo.recent_overseas(days=2)  # type: ignore[attr-defined]
            lhb_market = await repo.latest_lhb_market(days=5)  # type: ignore[attr-defined]

        if not emotion:
            gaps.append("emotion_history.empty")
        if margin is None:
            gaps.append("margin.empty")
        if not themes:
            gaps.append("theme_daily.empty")
        if not overseas:
            gaps.append("overseas.empty")
        if not lhb_market:
            gaps.append("lhb_market.empty")

        latest: dict[str, dict] = {}
        for row in overseas:
            latest.setdefault(row["secid"], row)
        overseas_rows = [
            {
                "secid": secid,
                "label": OVERSEAS_LABELS.get(secid, secid),
                "us_date": row["us_date"],
                "close": jsonable(row["close"]),
                "change_pct": jsonable(row["change_pct"]),
            }
            for secid, row in latest.items()
        ]

        fact = {
            "emotion": [
                {key: jsonable(value) for key, value in row.items()} for row in emotion
            ],
            "margin": (
                {key: jsonable(value) for key, value in margin.items()} if margin else None
            ),
            "themes": [
                {key: jsonable(value) for key, value in row.items()} for row in themes
            ],
            "overseas": overseas_rows,
            "lhb_market": [
                {key: jsonable(value) for key, value in row.items()} for row in lhb_market
            ],
        }
        if emotion:
            evidence.append(f"emotion_daily {len(emotion)} 天")
        if themes:
            evidence.append(f"theme_daily {len(themes)} 行")
        return ToolResult.ok_result(
            fact,
            as_of=now_utc(),
            evidence="，".join(evidence) if evidence else None,
            notes=list(gaps),
        )


class GetSealDay:
    """封单走势：当日 4 个时点的封单家数/总额/平均封单比 + 最新时点前 5 名。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self) -> ToolResult:
        async with self._repo_scope() as repo:
            fact = await repo.seal_day()  # type: ignore[attr-defined]
        if not fact.get("slots"):
            return ToolResult.missing("seal.empty", as_of=now_utc())
        return ToolResult.ok_result(fact, as_of=now_utc())


class GetSectorWater:
    """板块水位：成交额占比 + 相对 5 日均值的水位（crowd）。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self, *, kind: str = "industry", limit: int = 8) -> ToolResult:
        async with self._repo_scope() as repo:
            fact = await repo.sector_water(kind=kind, limit=limit)  # type: ignore[attr-defined]
        if not fact.get("boards"):
            return ToolResult.missing("sector_water.empty", as_of=now_utc())
        return ToolResult.ok_result(fact, as_of=now_utc(), evidence=f"sector_daily {fact['kind']}")


class GetNews:
    """资讯流：按发布时间倒序读本地库（财联社电报等）。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self, *, limit: int = 30, source: str | None = None) -> ToolResult:
        async with self._repo_scope() as repo:
            rows = await repo.recent_news(limit=min(limit, 100), source=source)
        if not rows:
            return ToolResult.missing("news.empty", as_of=now_utc())
        return ToolResult.ok_result({"count": len(rows), "news": rows}, as_of=now_utc())


class GetAuction:
    """集合竞价榜：某交易日竞价额前 N 名（默认最近一天）。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self, *, trade_date=None, limit: int = 50) -> ToolResult:
        async with self._repo_scope() as repo:
            fact = await repo.auction_top(trade_date=trade_date, limit=min(limit, 200))
        if not fact.get("rows"):
            return ToolResult.missing("auction.empty", as_of=now_utc())
        return ToolResult.ok_result(fact, as_of=now_utc())
