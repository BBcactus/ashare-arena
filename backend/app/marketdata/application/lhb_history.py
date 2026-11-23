"""龙虎榜辅助读用例：日期条 / 活跃席位 / 资金画像（全部读本地库）。"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import now_cn, now_utc

RepoScope = Callable[[], AbstractAsyncContextManager[object]]


class GetLhbDates:
    """龙虎榜全部交易日（日期条；分页/截断标记由路由层统一补）。

    本地 `lhb_market_stat` 有 1239 个交易日（2026-11-24 实测），只取最近 N 个却不给
    total 时，前端/agent 无法判断「日期条见底」还是「被截断」，所以这里全量返回。
    """

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self) -> ToolResult:
        async with self._repo_scope() as repo:
            rows = await repo.recent_lhb_dates(limit=None)  # type: ignore[attr-defined]
        if not rows:
            return ToolResult.missing("lhb.dates_empty", as_of=now_utc())
        return ToolResult.ok_result(
            {"count": len(rows), "dates": rows}, as_of=now_utc(), evidence="lhb_market_stat"
        )


class GetLhbSeats:
    """活跃席位：最新一版席位画像（评级/评分/次日收益）。

    本地 2026-11-19 共 184 个席位；仓储全量返回，路由层负责分页并给 total。
    """

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self) -> ToolResult:
        async with self._repo_scope() as repo:
            rows = await repo.latest_seat_stats(limit=None)  # type: ignore[attr-defined]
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
    """资金画像：别名维度的游资/机构画像（全量 93 条，分页在路由层）。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self, *, alias_type: str | None = None) -> ToolResult:
        async with self._repo_scope() as repo:
            rows = await repo.alias_profiles(limit=None, alias_type=alias_type)  # type: ignore[attr-defined]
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
