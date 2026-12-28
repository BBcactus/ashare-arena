"""watch 事件所需的本地事实读取用例（只读，不打上游）。

- `GetWatchStockFacts`：截至昨日的最近 5 根日线收盘（站回 MA5 判定）、
  昨日涨停池连板高度（龙头断板判定）；
- `GetWatchSectorFacts`：`sector_flow_tick` 最新与上一拍的板块聚合快照
  （板块资金转正 / 板块阈值条件）。

所有缺失一律返回空/None，由 agent 评估器记 gap，不补 0。
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.shared.kernel.time import trade_date_of

RepoScope = Callable[[], AbstractAsyncContextManager[object]]


def _dec(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return out if out.is_finite() else None


class GetWatchStockFacts:
    """个股本地事实：MA5 所需收盘序列 + 昨日连板数。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def get_ma_closes(
        self, codes: Sequence[str], *, as_of: datetime
    ) -> dict[str, tuple[Decimal, ...]]:
        wanted = sorted({str(code).strip() for code in codes if str(code).strip()})
        if not wanted:
            return {}
        day = trade_date_of(as_of)
        async with self._repo_scope() as repo:
            rows = await repo.watch_ma_closes(wanted, day)  # type: ignore[attr-defined]
        grouped: dict[str, list[Decimal]] = defaultdict(list)
        for row in rows:
            close = _dec(row.get("close"))
            if close is not None:
                grouped[str(row["code"])].append(close)
        # repo 按 trade_date ASC 返回：旧→新
        return {code: tuple(values) for code, values in grouped.items()}

    async def get_prev_limit_days(
        self, codes: Sequence[str], *, as_of: datetime
    ) -> dict[str, int]:
        wanted = sorted({str(code).strip() for code in codes if str(code).strip()})
        if not wanted:
            return {}
        day = trade_date_of(as_of)
        async with self._repo_scope() as repo:
            rows = await repo.watch_prev_limit_days(wanted, day)  # type: ignore[attr-defined]
        out: dict[str, int] = {}
        for row in rows:
            raw = row.get("limit_days")
            if isinstance(raw, int):
                out[str(row["code"])] = raw
            elif isinstance(raw, str) and raw.strip().isdigit():
                out[str(row["code"])] = int(raw.strip())
        return out


class GetWatchSectorFacts:
    """板块盘中快照：最新一拍 + 上一拍的成分聚合。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def get_sector_snapshots(
        self, codes: Sequence[str], *, as_of: datetime
    ) -> dict[str, dict[str, Any]]:
        wanted = sorted({str(code).strip().upper() for code in codes if str(code).strip()})
        if not wanted:
            return {}
        day = trade_date_of(as_of)
        async with self._repo_scope() as repo:
            captures = await repo.watch_sector_captures(day, as_of)  # type: ignore[attr-defined]
            if not captures:
                return {}
            names = await repo.watch_sector_names(wanted)  # type: ignore[attr-defined]
            rows = await repo.watch_sector_aggregate(wanted, day, captures)  # type: ignore[attr-defined]
        name_by_code = {
            str(row["board_code"]): str(row.get("board_name") or "")
            for row in names
        }
        latest_cap = max(captures)
        prev_cap = min(captures) if len(captures) > 1 else None
        by_code: dict[str, dict[datetime, dict[str, Any]]] = defaultdict(dict)
        for row in rows:
            by_code[str(row["board_code"])][row["captured_at"]] = row
        out: dict[str, dict[str, Any]] = {}
        for code in wanted:
            snaps = by_code.get(code)
            if not snaps or latest_cap not in snaps:
                continue
            latest = snaps[latest_cap]
            prev = snaps.get(prev_cap) if prev_cap is not None else None
            main_net = _dec(latest.get("main_net"))
            prev_main_net = _dec(prev.get("main_net")) if prev else None
            change_pct = _dec(latest.get("change_pct"))
            prev_change_pct = _dec(prev.get("change_pct")) if prev else None
            amount = _dec(latest.get("amount"))
            main_pct = (
                main_net / amount
                if main_net is not None and amount is not None and amount > 0
                else None
            )
            speed_pct = (
                change_pct - prev_change_pct
                if change_pct is not None and prev_change_pct is not None
                else None
            )
            out[code] = {
                "code": code,
                "name": name_by_code.get(code, ""),
                "as_of": latest_cap,
                "main_net": main_net,
                "main_net_prev": prev_main_net,
                "change_pct": change_pct,
                "main_pct": main_pct,
                "speed_pct": speed_pct,
            }
        return out
