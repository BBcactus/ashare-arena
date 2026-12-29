"""板块全景用例：板块榜 / 资金池 / 板块详情（全部读本地库）。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime, time

from app.marketdata.application.sector_flow_local import (
    DEFAULT_POLL_SECONDS,
    live_capture_usable,
)
from app.marketdata.application.sector_member_quotes import build_member_quote_rows
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.pinyin import pinyin_of
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import combine_cn, now_cn, to_cn, trade_date_of

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

KINDS = ("industry", "concept")
KIND_LABELS = {"industry": "行业", "concept": "概念"}


def _keyword_hit(row: dict, keyword: str) -> bool:
    if not keyword:
        return True
    name = row.get("board_name") or ""
    full, initials = pinyin_of(name)
    fields = [row.get("board_code") or "", name, initials, full]
    return any(keyword in field.lower() for field in fields if field)


class GetSectorBoard:
    """板块榜：按成交额占比排序，带水位（对比前几日均值）与占比分位。

    两个数据源，与 `/sector-water` 口径一致、按时间自动切换：

    - **盘中**：当天 `sector_daily` / `sector_flow_daily` 还没落库时，当天行从
      `sector_flow_tick`（`sector-flow-live` 每 2 分钟一拍的全市场逐只快照）现算，
      `trade_date=今天`、`stale=false`，`as_of` 是那一拍的采集时点；
    - **收盘后 / 历史日**：两张日频表**都有数据的最新共同交易日**，整行同日、不混拼
      （`sector_board_rows`）。

    读路径**只查库**，不现场打上游。
    """

    def __init__(
        self,
        repo_scope: RepoScope,
        *,
        clock: Callable[[], datetime] = now_cn,
        live_max_age_seconds: float = DEFAULT_POLL_SECONDS * 2,
    ) -> None:
        self._repo = repo_scope
        self._clock = clock
        self._live_max_age_seconds = live_max_age_seconds

    async def execute(
        self,
        *,
        kind: str = "industry",
        q: str | None = None,
        sort: str = "share",
        now: datetime | None = None,
    ) -> ToolResult:
        """返回该 kind 的全量板块，再由路由统一分页。

        分页由路由层的 `page_fact` 统一做：用例再切一刀会让 `pagination.total`
        只统计切后的条数，调用方看不出还有多少（item 146）。
        """
        if kind not in KINDS:
            raise InvalidArgument(f"kind 必须是 {'/'.join(KINDS)}")
        if sort not in {"share", "change", "zt"}:
            raise InvalidArgument("sort 必须是 share/change/zt")
        moment = to_cn(now or self._clock())
        today = trade_date_of(moment)
        async with self._repo() as repo:
            payload: dict | None = None
            live_captured_at: datetime | None = None
            latest_daily = await repo.sector_daily_latest(kind=kind)  # type: ignore[attr-defined]
            if latest_daily is None or latest_daily < today:
                # 今天还没收盘定格：先看盘中 tick 快照是否新鲜，新鲜就现算当天行。
                captured_at = await repo.latest_sector_flow_capture(trade_date=today)  # type: ignore[attr-defined]
                if live_capture_usable(
                    captured_at=captured_at,
                    now=moment,
                    max_age_seconds=self._live_max_age_seconds,
                ):
                    payload = await repo.sector_board_live_rows(  # type: ignore[attr-defined]
                        kind=kind, today=today, captured_at=captured_at
                    )
                    live_captured_at = captured_at
            if payload is None:
                # 历史日（或今天无新鲜快照）：整行走「同日」日频读列，行为不变。
                payload = await repo.sector_board_rows(kind=kind)  # type: ignore[attr-defined]
        boards = payload.get("boards") or []
        keyword = (q or "").strip().lower()
        if keyword:
            boards = [row for row in boards if _keyword_hit(row, keyword)]
        if sort == "change":
            boards.sort(key=lambda row: _num(row.get("change_pct")), reverse=True)
        elif sort == "zt":
            boards.sort(key=lambda row: (_num(row.get("zt_count")), _num(row.get("share"))), reverse=True)
        else:
            boards.sort(key=lambda row: _num(row.get("share")), reverse=True)
        for rank, row in enumerate(boards, 1):
            row["rank"] = rank
        trade_date = payload.get("trade_date")
        notes: list[str] = [] if boards else ["本地库没有该板块类型的成交额数据"]
        flow_missing = sum(1 for row in boards if row.get("flow_missing"))
        snapshot_missing = sum(1 for row in boards if row.get("snapshot_missing"))
        if flow_missing:
            notes.append(
                f"{flow_missing} 个板块在 {trade_date} 无资金流行："
                "main_net / change_pct 为 null（不是 0），看 flow_missing"
            )
        fact = {
            "kind": kind,
            "trade_date": trade_date,
            "count": len(boards),
            "boards": boards,
            "flow_missing_count": flow_missing,
            "notes": notes,
            "coverage": {"total": len(boards), "quoted": len(boards) - snapshot_missing, "missing": snapshot_missing}
            if payload.get("coverage") is not None else None,
        }
        if not boards:
            # 两张表凑不出同一个交易日时不拼行，原样把仓库层的原因报成 gap
            return ToolResult.missing(
                payload.get("gap") or "sector_board.empty",
                evidence="sector_daily + sector_flow_daily（本地库）",
                notes=[f"{KIND_LABELS.get(kind, kind)}板块暂无数据"],
            )
        if live_captured_at is not None:
            # 盘中当天：数据日就是今天、来自 tick 快照，不能标 stale（「不是今天」的 note 只
            # 对回退到历史收盘定格的行成立）。
            fact["stale"] = False
            fact["data_source"] = "sector_flow_tick"
            fact["source"] = "local"
            fact["captured_at"] = live_captured_at
            return ToolResult.ok_result(
                fact,
                as_of=to_cn(live_captured_at),
                evidence=(
                    f"sector_flow_tick {kind}（盘中 2 分钟全市场快照，Σ成分股成交额 ÷ "
                    f"同 kind 板块成交额；crowd 分母为最近 5 个交易日收盘 share 均值）"
                ),
            )
        # as_of 是**数据日**（两张表共同的最新交易日），不是请求时刻：
        # 盘后当日资金流没落库时整行回退到旧一天，前端据此显示「数据日」。
        day = date.fromisoformat(str(trade_date))
        fact["stale"] = day < today
        if fact["stale"]:
            notes.append(f"板块榜取最近同日（水位+资金流）交易日 {trade_date}，不是今天")
        return ToolResult.ok_result(
            fact, as_of=combine_cn(day, time(15, 0)), evidence="sector_daily + sector_flow_daily（本地库）"
        )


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
            local_history = await repo.sector_local_history_rows(code, days=days)
        board = payload["board"]
        member_quotes = build_member_quote_rows(members)
        notes = [] if members else ["本地库没有该板块成分股"]
        history_source = "sector_daily"
        if (
            sum(row.get("share") is not None for row in payload["history"]) < 2
            and sum(row.get("share") is not None for row in local_history) >= 2
        ):
            history_source = "local_members_daily"
            notes.append("历史图取同日成分聚合口径；与上方官方快照独立，不是官方板块指数")
        if not local_history:
            notes.append("尚无历史成分快照补算结果；不会用当前成分倒填过去")
        if board.get("snapshot_missing"):
            notes.append("板块目录已收录，尚无每日行情快照")
        if board.get("flow_missing"):
            notes.append(
                f"该板块在 {board.get('trade_date')} 无资金流行："
                "main_net / change_pct 为 null（不是 0）"
            )
        if member_quotes["missing_quote_count"] or member_quotes["stale_count"]:
            notes.append(
                f"成分股行情取每只最新一根日线：{member_quotes['missing_quote_count']} 只无日线"
                f"（price=null），{member_quotes['stale_count']} 只最后一根早于"
                f" {member_quotes['trade_date']}（可能是停牌，也可能是日线尚未采到）"
            )
        if member_quotes["turnover_missing_count"]:
            notes.append(
                f"{member_quotes['turnover_missing_count']} 只成分股没有换手率"
                "（缺流通股本或当日无成交，turnover_pct=null）"
            )
        raw_day = board.get("trade_date")
        board_day = date.fromisoformat(str(raw_day)) if raw_day else None
        profile = ToolResult.ok_result(
            {
                "board": board,
                "history": payload["history"],
                "local_history": local_history,
                "history_source": history_source,
                "share_window": payload["share_window"],
                "flow": payload["flow"],
                "members": member_quotes["members"],
                "member_count": len(member_quotes["members"]),
                "member_trade_date": member_quotes["trade_date"],
                "member_missing_quote_count": member_quotes["missing_quote_count"],
                "member_stale_count": member_quotes["stale_count"],
                "member_turnover_missing_count": member_quotes["turnover_missing_count"],
                "notes": notes,
            },
            as_of=combine_cn(board_day, time(15, 0)) if board_day else now_cn(),
            evidence="sector_daily / sector_flow_daily / sector_member / sector_daily_local（本地库，来源独立）",
        )
        return profile


__all__ = ["GetSectorBoard", "GetSectorPool", "GetSectorProfile"]
