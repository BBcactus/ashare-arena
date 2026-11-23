"""龙虎榜辅助读用例：日期条 / 活跃席位 / 资金画像（全部读本地库）。"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import now_cn, now_utc

RepoScope = Callable[[], AbstractAsyncContextManager[object]]


class GetLhbDates:
    """最近 N 个龙虎榜交易日（日期条）。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self, *, limit: int = 12) -> ToolResult:
        async with self._repo_scope() as repo:
            rows = await repo.recent_lhb_dates(limit=limit)  # type: ignore[attr-defined]
        if not rows:
            return ToolResult.missing("lhb.dates_empty", as_of=now_utc())
        return ToolResult.ok_result(
            {"count": len(rows), "dates": rows}, as_of=now_utc(), evidence="lhb_market_stat"
        )


class GetLhbSeats:
    """活跃席位：最新一版席位画像（评级/评分/次日收益）。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self, *, limit: int = 50) -> ToolResult:
        async with self._repo_scope() as repo:
            rows = await repo.latest_seat_stats(limit=limit)  # type: ignore[attr-defined]
        if not rows:
            return ToolResult.missing(
                "lhb.seats_empty",
                as_of=now_cn(),
                notes=[
                    "本地库缺少席位画像：需先回补历史龙虎榜数据，见 docs/data-bootstrap.md"
                ],
            )
        return ToolResult.ok_result(
            {"count": len(rows), "seats": rows},
            as_of=now_utc(),
            evidence=f"lhb_seat_stats {rows[0]['as_of_date']}",
        )


class GetLhbProfiles:
    """资金画像：别名维度的游资/机构画像。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self, *, limit: int = 50, alias_type: str | None = None) -> ToolResult:
        async with self._repo_scope() as repo:
            rows = await repo.alias_profiles(limit=limit, alias_type=alias_type)  # type: ignore[attr-defined]
        if not rows:
            return ToolResult.missing(
                "lhb.profiles_empty",
                as_of=now_cn(),
                notes=[
                    "本地库缺少别名画像：需先回补历史龙虎榜数据，见 docs/data-bootstrap.md"
                ],
            )
        return ToolResult.ok_result(
            {"count": len(rows), "profiles": rows},
            as_of=now_utc(),
            evidence="lhb_alias_profile（游资别名汇总，窗口见 window_days）",
        )
