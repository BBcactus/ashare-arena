"""板块全景用例：板块榜 / 资金池 / 板块详情（全部读本地库）。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime

from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.pinyin import pinyin_of
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import now_cn

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

KINDS = ("industry", "concept")
KIND_LABELS = {"industry": "行业", "concept": "概念"}


def _keyword_hit(row: dict, keyword: str) -> bool:
    if not keyword:
        return True
    name = row.get("board_name") or ""
    initials, full = pinyin_of(name)
    fields = [row.get("board_code") or "", name, initials, full]
    return any(keyword in field.lower() for field in fields if field)


class GetSectorBoard:
    """板块榜：按成交额占比排序，带水位（对比前几日均值）与占比分位。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo = repo_scope

    async def execute(
        self,
        *,
        kind: str = "industry",
        limit: int = 200,
        q: str | None = None,
        sort: str = "share",
    ) -> ToolResult:
        if kind not in KINDS:
            raise InvalidArgument(f"kind 必须是 {'/'.join(KINDS)}")
        limit = max(1, min(limit, 600))
        async with self._repo() as repo:
            payload = await repo.sector_board_rows(kind=kind)
        boards = payload.get("boards") or []
        keyword = (q or "").strip().lower()
        if keyword:
            boards = [row for row in boards if _keyword_hit(row, keyword)]
        if sort == "change":
            boards.sort(key=lambda row: _num(row.get("change_pct")), reverse=True)
        elif sort == "zt":
            boards.sort(key=lambda row: (row.get("zt_count") or 0), reverse=True)
        fact = {
            "kind": kind,
            "trade_date": payload.get("trade_date"),
            "count": len(boards),
            "boards": boards[:limit],
            "notes": [] if boards else ["本地库没有该板块类型的成交额数据"],
        }
        if not boards:
            return ToolResult.missing(
                "sector_board.empty",
                evidence="sector_daily（本地库）",
                notes=[f"{KIND_LABELS.get(kind, kind)}板块暂无数据"],
            )
        return ToolResult.ok_result(fact, as_of=now_cn(), evidence="sector_daily（本地库）")


def _num(value) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return float("-inf")


class GetSectorPool:
    """资金池：最新资金流日的主力净流入 / 净流出榜。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo = repo_scope

    async def execute(self, *, kind: str = "industry", limit: int = 10) -> ToolResult:
        if kind not in KINDS:
            raise InvalidArgument(f"kind 必须是 {'/'.join(KINDS)}")
        limit = max(1, min(limit, 50))
        async with self._repo() as repo:
            fact = await repo.sector_pool_rows(kind=kind, limit=limit)
        if not fact.get("inflow") and not fact.get("outflow"):
            return ToolResult.missing(
                "sector_pool.empty",
                evidence="sector_flow_daily（本地库）",
                notes=[f"{KIND_LABELS.get(kind, kind)}板块暂无资金流数据"],
            )
        fact["kind"] = kind
        return ToolResult.ok_result(
            fact, as_of=now_cn(), evidence="sector_flow_daily（本地库）"
        )


class GetSectorProfile:
    """板块详情：最新一日概况 + 近 N 日占比/资金曲线 + 成分股。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo = repo_scope

    async def execute(
        self, sector_code: str, *, days: int = 60, now: datetime | None = None
    ) -> ToolResult:
        code = (sector_code or "").strip().upper()
        if not code:
            raise InvalidArgument("sector_code 不能为空")
        days = max(5, min(days, 260))
        async with self._repo() as repo:
            payload = await repo.sector_profile_rows(code, days=days)
            if payload is None:
                raise NotFound(f"板块 {code} 没有本地数据")
            members = await repo.sector_member_rows(code)
        profile = ToolResult.ok_result(
            {
                "board": payload["board"],
                "history": payload["history"],
                "share_window": payload["share_window"],
                "flow": payload["flow"],
                "members": members,
                "member_count": len(members),
                "notes": [] if members else ["本地库没有该板块成分股"],
            },
            as_of=now_cn(),
            evidence="sector_daily / sector_flow_daily / sector_member（本地库）",
        )
        return profile


__all__ = ["GetSectorBoard", "GetSectorPool", "GetSectorProfile"]
