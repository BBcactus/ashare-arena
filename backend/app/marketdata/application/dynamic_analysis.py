"""动态分析读用例：板块多日趋势矩阵 / 盘中板块轮动 / 题材次日验证 / 前向收益导出。

设计口径：
- 全部读本地库（`sector_flow_daily` / `sector_flow_tick` / `theme_daily` / `zt_pool` /
  `zb_pool` / `kline_daily`），不打上游、不写库；
- 板块当日官方资金流 15:40 才落库：若当日 `sector_flow_tick` 已有 15:00 最后一拍而
  `sector_flow_daily` 尚未覆盖多数板块，则用该拍成分股聚合值生成 **provisional**
  行（`change_pct` 为成分算术平均、`main_net` 为成分主力净额求和、`close` 按前收
  估算），并在 evidence/notes 明示；不是官方终值，不冒充官方；
- 缺失数据一律 `None`/gap，不补 0。
"""
from __future__ import annotations

import bisect
import json
import statistics
from collections import defaultdict
from collections.abc import Callable, Iterable
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime, timedelta
from typing import Any

from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import now_cn
from app.shared.kernel.trading_rules import normalize_code

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

_KINDS = ("industry", "concept")
_TREND_SORT_FIELDS = (
    "change_pct",
    "main_net",
    "main_net_5d",
    "main_net_20d",
    "ret_5d",
    "ret_20d",
    "zt_count",
    "zt_sum_5d",
    "board_code",
)
_TREND_EVIDENCE = (
    "本地 sector_flow_daily（官方日频，15:40 采集）+ zt_pool×sector_member（涨停家数）"
    "+ sector_flow_tick 最后一拍（当日 15:40 前 provisional）"
)
_ROTATION_EVIDENCE = (
    "本地 sector_flow_tick（盘中每 2 分钟一拍，保留 5 天）× sector_member 聚合："
    "change_pct=成分股涨跌幅算术平均，speed_pct=窗口内百分点差，rank 为同 kind 横截面名次"
)
_THEME_EVIDENCE = (
    "本地 theme_daily 聚类 + zt_pool/zb_pool + kline_daily 现算：次日溢价用次日开盘/收盘/"
    "最高相对当日收盘，晋级率=次日仍在涨停池，炸板率=次日进入炸板池"
)
_FORWARD_EVIDENCE = (
    "本地 kline_daily（stock，原始收盘价，不复权）/ sector_flow_daily（sector）现算；"
    "forward_ret_Nd = 第 N 个交易日后收盘 / 信号日收盘 − 1"
)


def _f(value: Any, digits: int | None = None) -> float | None:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return round(num, digits) if digits is not None else num


def _ratio(value: Any, digits: int = 6) -> float | None:
    return _f(value, digits)


def _parse_codes(raw: str | None) -> list[str]:
    if not raw:
        return []
    seen: list[str] = []
    for part in str(raw).replace("，", ",").split(","):
        item = part.strip()
        if item and item not in seen:
            seen.append(item)
    return seen


def _mean_or_none(values: Iterable[float]) -> float | None:
    vals = list(values)
    return sum(vals) / len(vals) if vals else None


# --------------------------------------------------------------------------- 板块趋势矩阵
class GetSectorTrendMatrix:
    """全板块多日趋势矩阵：最新快照 + 多日收益/均线/资金/涨停家数 + 领涨股。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(
        self,
        *,
        kind: str = "concept",
        days: int = 20,
        board_codes: str | None = None,
        include_series: bool = False,
        limit: int = 50,
        sort: str = "change_pct",
        order: str = "desc",
    ) -> ToolResult:
        if kind not in _KINDS:
            raise InvalidArgument(f"kind 只能是 {'/'.join(_KINDS)}，收到 {kind!r}")
        if not 5 <= days <= 60:
            raise InvalidArgument(f"days 必须在 5–60 之间，收到 {days}")
        if not 1 <= limit <= 600:
            raise InvalidArgument(f"limit 必须在 1–600 之间，收到 {limit}")
        if sort not in _TREND_SORT_FIELDS:
            raise InvalidArgument(
                f"sort 只能是 {'/'.join(_TREND_SORT_FIELDS)}，收到 {sort!r}"
            )
        if order not in ("asc", "desc"):
            raise InvalidArgument(f"order 只能是 asc/desc，收到 {order!r}")
        code_filter = [c.upper() for c in _parse_codes(board_codes)]
        if len(code_filter) > 60:
            raise InvalidArgument("board_codes 最多 60 个；全量看矩阵不要传 board_codes")

        async with self._repo_scope() as repo:
            meta = await repo.sector_meta(kind)  # type: ignore[attr-defined]
            fetch_limit = days + 20
            dates_desc = await repo.sector_flow_dates(kind, fetch_limit)  # type: ignore[attr-defined]
            if not dates_desc:
                return missing(
                    f"sector_trend_matrix.empty:{kind}",
                    evidence="本地 sector_flow_daily 没有该 kind 的日线；每日 15:40 采集后才能用",
                    as_of=now_cn(),
                )
            official_dates = sorted(dates_desc)
            earliest = official_dates[0]
            flow_rows = await repo.sector_flow_rows(kind, earliest)  # type: ignore[attr-defined]
            zt_rows = await repo.sector_zt_counts(kind, earliest)  # type: ignore[attr-defined]

            # 当日官方资金流是否已覆盖足够多板块（相对近期完整日的 90%）；否则用 tick 最后一拍 provisional。
            meta_codes = {row["board_code"] for row in meta}
            flow_by_date_count: dict[date, int] = defaultdict(int)
            flow_map: dict[str, dict[date, dict[str, Any]]] = defaultdict(dict)
            for row in flow_rows:
                day = row["trade_date"]
                flow_map[row["board_code"]][day] = row
                if row["board_code"] in meta_codes:
                    flow_by_date_count[day] += 1

            tick = await repo.latest_tick_session()  # type: ignore[attr-defined]
            provisional = None
            provisional_meta: dict[str, Any] | None = None
            if tick is not None:
                tick_day, captured_at = tick
                historical_counts = [
                    cnt
                    for d, cnt in flow_by_date_count.items()
                    if d != tick_day and cnt > 0
                ]
                expected_boards = max(
                    historical_counts, default=len(meta_codes) or 1
                )
                coverage = flow_by_date_count.get(tick_day, 0) / expected_boards
                if coverage < 0.9:
                    # 官方只有零散行或尚未落库 → 当日统一用 tick 聚合，避免半官方半估算混用。
                    for board_map in flow_map.values():
                        board_map.pop(tick_day, None)
                    if tick_day in official_dates:
                        official_dates = [d for d in official_dates if d != tick_day]
                    provisional_meta = await repo.sector_tick_provisional(  # type: ignore[attr-defined]
                        kind, tick_day, captured_at
                    )
                    provisional = {
                        "trade_date": tick_day.isoformat(),
                        "captured_at": captured_at.isoformat(),
                        "member_source": "sector_flow_tick",
                        "note": "官方 sector_flow_daily 15:40 才落库；当日值为盘中最后一拍成分股聚合（close 为按前收估算）",
                    }
                    tick_flow = {row["board_code"]: row for row in provisional_meta}
                    tick_zt = {
                        row["board_code"]: row["zt_count"]
                        for row in await repo.sector_zt_counts(  # type: ignore[attr-defined]
                            kind, tick_day, until=tick_day
                        )
                    }
                    for board_code in meta_codes:
                        row = tick_flow.get(board_code)
                        if row is None:
                            continue
                        prev = flow_map.get(board_code, {})
                        prev_dates = sorted(prev)
                        prev_close = (
                            _f(prev[prev_dates[-1]]["close"]) if prev_dates else None
                        )
                        chg = _f(row["change_pct"])
                        est_close = (
                            round(prev_close * (1 + chg), 3)
                            if prev_close is not None and chg is not None
                            else None
                        )
                        flow_map[board_code][tick_day] = {
                            "board_code": board_code,
                            "trade_date": tick_day,
                            "close": est_close,
                            "change_pct": chg,
                            "main_net": row["main_net"],
                            "main_pct": None,
                            "zt_count": tick_zt.get(board_code, 0),
                            "provisional": True,
                        }

            all_dates = sorted(set(official_dates) | ({tick[0]} if provisional else set()))
            if not all_dates:
                return missing(
                    f"sector_trend_matrix.empty:{kind}",
                    evidence="本地没有可用的板块日线或盘中快照",
                    as_of=now_cn(),
                )
            output_dates = all_dates[-days:]
            zt_map: dict[str, dict[date, int]] = defaultdict(dict)
            for row in zt_rows:
                zt_map[row["board_code"]][row["trade_date"]] = int(row["zt_count"] or 0)

            # 领涨股：输出窗口最后一天（provisional 用 tick，否则用 kline_daily）
            last_date = output_dates[-1]
            leaders: dict[str, dict[str, Any]] = {}
            if provisional and last_date == tick[0]:  # type: ignore[index]
                leader_rows = await repo.sector_leaders_from_tick(  # type: ignore[attr-defined]
                    kind, tick[0], tick[1]  # type: ignore[index]
                )
            else:
                leader_rows = await repo.sector_leaders_from_kline(kind, last_date)  # type: ignore[attr-defined]
            for row in leader_rows:
                leaders[row["board_code"]] = {
                    "code": row["code"],
                    "name": row["name"],
                    "change_pct": _ratio(row["change_pct"]),
                }

            # 每板块按 all_dates 对齐（含窗口前 20 日供均线计算）
            boards: list[dict[str, Any]] = []
            for meta_row in meta:
                board_code = meta_row["board_code"]
                if code_filter and board_code not in code_filter:
                    continue
                board_flow = flow_map.get(board_code, {})
                closes: list[float | None] = []
                changes: list[float | None] = []
                flows: list[float | None] = []
                zts: list[int | None] = []
                for d in all_dates:
                    row = board_flow.get(d)
                    closes.append(_f(row["close"]) if row else None)
                    changes.append(_ratio(row["change_pct"]) if row else None)
                    flows.append(_f(row["main_net"]) if row else None)
                    if row and row.get("zt_count") is not None:
                        zts.append(int(row["zt_count"]))
                    else:
                        zts.append(zt_map.get(board_code, {}).get(d))

                def ma_at(idx: int, n: int, closes: list[Any] = closes) -> float | None:
                    if idx + 1 < n:
                        return None
                    window = closes[idx - n + 1 : idx + 1]
                    if any(v is None for v in window):
                        return None
                    return round(sum(window) / n, 4)  # type: ignore[arg-type]

                ma5_arr = [ma_at(i, 5) for i in range(len(all_dates))]
                ma10_arr = [ma_at(i, 10) for i in range(len(all_dates))]
                ma20_arr = [ma_at(i, 20) for i in range(len(all_dates))]

                # 输出窗口切片（all_dates 的后 days 个）
                start_idx = len(all_dates) - len(output_dates)
                out_close = closes[start_idx:]
                out_change = changes[start_idx:]
                out_flow = flows[start_idx:]
                out_zt = zts[start_idx:]
                out_ma5 = ma5_arr[start_idx:]
                out_ma10 = ma10_arr[start_idx:]
                out_ma20 = ma20_arr[start_idx:]

                def last_valid(seq: list[Any]) -> Any:
                    for v in reversed(seq):
                        if v is not None:
                            return v
                    return None

                latest_close = last_valid(out_close)
                latest_change = last_valid(out_change)
                latest_flow = last_valid(out_flow)
                latest_zt = last_valid(out_zt)
                latest_row_idx = None
                for idx in range(len(output_dates) - 1, -1, -1):
                    if out_close[idx] is not None or out_change[idx] is not None:
                        latest_row_idx = idx
                        break
                latest_date = output_dates[latest_row_idx] if latest_row_idx is not None else last_date
                latest_ma5 = ma5_arr[start_idx + latest_row_idx] if latest_row_idx is not None else None
                latest_ma10 = ma10_arr[start_idx + latest_row_idx] if latest_row_idx is not None else None
                latest_ma20 = ma20_arr[start_idx + latest_row_idx] if latest_row_idx is not None else None
                latest_is_provisional = bool(
                    latest_row_idx is not None
                    and provisional
                    and output_dates[latest_row_idx] == tick[0]  # type: ignore[index]
                    and board_flow.get(output_dates[latest_row_idx], {}).get("provisional")
                )

                def ret(n: int, closes: list[Any] = closes) -> float | None:
                    end_idx = None
                    for idx in range(len(closes) - 1, -1, -1):
                        if closes[idx] is not None:
                            end_idx = idx
                            break
                    if end_idx is None or end_idx - n < 0:
                        return None
                    base = closes[end_idx - n]
                    last = closes[end_idx]
                    if base is None or last is None or base <= 0:
                        return None
                    return round(last / base - 1, 6)

                def sum_flow(n: int, out_flow: list[Any] = out_flow) -> float | None:
                    vals = [v for v in out_flow[-n:] if v is not None]
                    return round(sum(vals), 2) if vals else None

                def sum_zt(n: int, out_zt: list[Any] = out_zt) -> int | None:
                    vals = [v for v in out_zt[-n:] if v is not None]
                    return int(sum(vals)) if vals else None

                item: dict[str, Any] = {
                    "board_code": board_code,
                    "board_name": meta_row["board_name"],
                    "kind": kind,
                    "latest_trade_date": latest_date.isoformat(),
                    "provisional": latest_is_provisional,
                    "close": _f(latest_close, 3),
                    "change_pct": _ratio(latest_change),
                    "ma5": latest_ma5,
                    "ma10": latest_ma10,
                    "ma20": latest_ma20,
                    "above_ma5": (
                        None if latest_close is None or latest_ma5 is None else latest_close > latest_ma5
                    ),
                    "above_ma10": (
                        None if latest_close is None or latest_ma10 is None else latest_close > latest_ma10
                    ),
                    "above_ma20": (
                        None if latest_close is None or latest_ma20 is None else latest_close > latest_ma20
                    ),
                    "ret_5d": ret(5),
                    "ret_10d": ret(10),
                    "ret_20d": ret(20),
                    "main_net": _f(latest_flow, 2),
                    "main_net_5d": sum_flow(5),
                    "main_net_10d": sum_flow(10),
                    "main_net_20d": sum_flow(20),
                    "zt_count": latest_zt,
                    "zt_sum_5d": sum_zt(5),
                    "zt_sum_10d": sum_zt(10),
                    "zt_sum_20d": sum_zt(20),
                    "leader": leaders.get(board_code),
                }
                if include_series:
                    item["series"] = {
                        "dates": [d.isoformat() for d in output_dates],
                        "close": [_f(v, 3) for v in out_close],
                        "change_pct": [_ratio(v) for v in out_change],
                        "ma5": out_ma5,
                        "ma10": out_ma10,
                        "ma20": out_ma20,
                        "main_net": [_f(v, 2) for v in out_flow],
                        "zt_count": out_zt,
                    }
                boards.append(item)

            if sort == "board_code":
                boards.sort(key=lambda row: row["board_code"], reverse=(order == "desc"))
            else:
                def _sort_key(row: dict[str, Any]) -> tuple[int, float, str]:
                    value = row.get(sort)
                    if value is None:
                        return (1, 0.0, row["board_code"])
                    number = float(value)
                    if order == "desc":
                        number = -number
                    return (0, number, row["board_code"])

                boards.sort(key=_sort_key)
            total_count = len(boards)
            for idx, row in enumerate(boards, start=1):
                row["rank"] = idx
            returned_boards = boards[:limit]

            notes: list[str] = []
            if provisional:
                notes.append(
                    "当日 sector_flow_daily 尚未完整（<90% 板块），矩阵最后一天为 "
                    "sector_flow_tick 最后一拍 provisional 聚合；close 为前收按成分平均涨跌幅估算，"
                    "ma5/10/20 使用估算收盘，15:40 后重查可得官方终值"
                )
            if not any(row.get("leader") for row in returned_boards):
                notes.append("最新交易日缺 kline_daily 或 tick 快照，leader 为空（不是没有领涨股）")
            if code_filter and total_count < len(code_filter):
                missing_codes = sorted(set(code_filter) - {row["board_code"] for row in boards})
                notes.append(f"未知/不在 {kind} 清单的 board_code：{','.join(missing_codes)}")
            if total_count > len(returned_boards):
                notes.append(
                    f"结果按 {sort} {order} 排序，仅返回前 {len(returned_boards)}/{total_count} 个；"
                    f"可用 limit（最大 600）、sort、order 或 board_codes 收敛"
                )

            fact = {
                "kind": kind,
                "days": days,
                "dates": [d.isoformat() for d in output_dates],
                "first_date": output_dates[0].isoformat(),
                "last_date": last_date.isoformat(),
                "provisional": provisional,
                "include_series": include_series,
                "sort": sort,
                "order": order,
                "limit": limit,
                "total_count": total_count,
                "returned": len(returned_boards),
                "truncated": total_count > len(returned_boards),
                "count": len(returned_boards),
                "boards": returned_boards,
            }
            return ok(fact, evidence=_TREND_EVIDENCE, as_of=now_cn(), notes=notes)


# --------------------------------------------------------------------------- 盘中板块轮动
class GetSectorRotation:
    """全板块盘中轮动序列：最新横截面排名/涨速 + 窗口内排名与资金变化（可选逐拍序列）。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(
        self,
        *,
        kind: str = "concept",
        trade_date: date | None = None,
        snapshots: int = 60,
        window_minutes: int = 5,
        board_codes: str | None = None,
        include_series: bool = False,
        limit: int = 50,
    ) -> ToolResult:
        if kind not in _KINDS:
            raise InvalidArgument(f"kind 只能是 {'/'.join(_KINDS)}，收到 {kind!r}")
        if not 1 <= snapshots <= 121:
            raise InvalidArgument("snapshots 须在 1–121 之间")
        if not 1 <= window_minutes <= 60:
            raise InvalidArgument("window_minutes 须在 1–60 之间")
        if not 1 <= limit <= 600:
            raise InvalidArgument("limit 须在 1–600 之间")
        code_filter = [c.upper() for c in _parse_codes(board_codes)]

        async with self._repo_scope() as repo:
            meta = await repo.sector_meta(kind)  # type: ignore[attr-defined]
            meta_map = {row["board_code"]: row["board_name"] for row in meta}
            tick = await repo.latest_tick_session()  # type: ignore[attr-defined]
            if tick is None:
                return missing(
                    "sector_rotation.empty",
                    evidence="本地 sector_flow_tick 没有盘中快照（采集未启动/非交易时段）",
                    as_of=now_cn(),
                )
            latest_day, _ = tick
            day = trade_date or latest_day
            captures = await repo.tick_day_captures(day)  # type: ignore[attr-defined]
            if not captures:
                return missing(
                    f"sector_rotation.empty:{day.isoformat()}",
                    evidence=f"本地 sector_flow_tick 没有 {day.isoformat()} 的快照（保留 5 天）",
                    as_of=now_cn(),
                )
            selected = captures[-snapshots:]
            rows = await repo.sector_rotation_rows(  # type: ignore[attr-defined]
                kind, day, selected[0], selected[-1]
            )

        # 每拍横截面排名（按 change_pct 降序）
        times = selected
        by_time: dict[datetime, list[dict[str, Any]]] = defaultdict(list)
        by_board: dict[str, dict[datetime, dict[str, Any]]] = defaultdict(dict)
        for row in rows:
            if row["board_code"] not in meta_map:
                continue
            by_time[row["captured_at"]].append(row)
            by_board[row["board_code"]][row["captured_at"]] = row

        rank_at: dict[datetime, dict[str, int]] = {}
        for at, items in by_time.items():
            ordered = sorted(
                items,
                key=lambda r: (r["change_pct"] is None, -(r["change_pct"] or 0.0), r["board_code"]),
            )
            rank_at[at] = {
                row["board_code"]: idx for idx, row in enumerate(ordered, start=1)
            }

        latest_at = times[-1]
        # 窗口基准时刻：不晚于 latest_at - window 的最后一拍（没有则最早一拍）
        target = latest_at - timedelta(minutes=window_minutes)
        base_idx = bisect.bisect_right(times, target) - 1
        base_idx = max(base_idx, 0)
        base_at = times[base_idx]
        elapsed_minutes = (latest_at - base_at).total_seconds() / 60.0

        # 逐拍涨速：每拍对窗口基准拍求百分点差（用于 rank 与 series）
        board_rows: list[dict[str, Any]] = []
        for board_code, series_map in by_board.items():
            if code_filter and board_code not in code_filter:
                continue
            latest = series_map.get(latest_at)
            if latest is None:
                continue

            def val_at(
                at: datetime, key: str, series_map: dict[Any, Any] = series_map
            ) -> float | None:
                row = series_map.get(at)
                return None if row is None else _f(row.get(key))

            chg_latest = val_at(latest_at, "change_pct")
            chg_base = val_at(base_at, "change_pct")
            speed = (
                round(chg_latest - chg_base, 6)
                if chg_latest is not None and chg_base is not None
                else None
            )
            speed_per_min = (
                round(speed / elapsed_minutes, 6)
                if speed is not None and elapsed_minutes > 0
                else None
            )
            mn_latest = val_at(latest_at, "main_net")
            mn_base = val_at(base_at, "main_net")
            mn_change = (
                round(mn_latest - mn_base, 2)
                if mn_latest is not None and mn_base is not None
                else None
            )
            rank_latest = rank_at.get(latest_at, {}).get(board_code)
            rank_base = rank_at.get(base_at, {}).get(board_code)
            rank_prev_at = times[-2] if len(times) >= 2 else None
            rank_prev = (
                rank_at.get(rank_prev_at, {}).get(board_code) if rank_prev_at else None
            )
            item: dict[str, Any] = {
                "board_code": board_code,
                "board_name": meta_map.get(board_code),
                "change_pct": _ratio(chg_latest),
                "speed_pct": speed,
                "speed_per_min_pct": speed_per_min,
                "rank": rank_latest,
                "rank_prev": rank_prev,
                "rank_change": (
                    rank_prev - rank_latest
                    if rank_prev is not None and rank_latest is not None
                    else None
                ),
                "rank_base": rank_base,
                "rank_change_window": (
                    rank_base - rank_latest
                    if rank_base is not None and rank_latest is not None
                    else None
                ),
                "main_net": _f(mn_latest, 2),
                "main_net_change": mn_change,
                "member_count": latest.get("member_count"),
            }
            if include_series:
                series_times: list[datetime] = []
                series_chg: list[float | None] = []
                series_speed: list[float | None] = []
                series_rank: list[int | None] = []
                series_flow: list[float | None] = []
                for idx, at in enumerate(times):
                    row = series_map.get(at)
                    if row is None:
                        continue
                    tgt = at - timedelta(minutes=window_minutes)
                    b_idx = bisect.bisect_right(times, tgt) - 1
                    base_t = times[max(b_idx, 0)]
                    base_row = series_map.get(base_t)
                    c_now = _f(row.get("change_pct"))
                    c_old = _f(base_row.get("change_pct")) if base_row else None
                    series_times.append(at)
                    series_chg.append(_ratio(c_now))
                    series_speed.append(
                        round(c_now - c_old, 6)
                        if c_now is not None and c_old is not None and idx > 0
                        else None
                    )
                    series_rank.append(rank_at.get(at, {}).get(board_code))
                    series_flow.append(_f(row.get("main_net"), 2))
                item["series"] = {
                    "times": [t.isoformat() for t in series_times],
                    "change_pct": series_chg,
                    "speed_pct": series_speed,
                    "rank": series_rank,
                    "main_net": series_flow,
                }
            board_rows.append(item)

        board_rows.sort(
            key=lambda row: (
                row["change_pct"] is None,
                -(row["change_pct"] or 0.0),
                row["board_code"],
            )
        )
        total = len(board_rows)
        limited = board_rows[:limit]

        notes: list[str] = []
        if trade_date is None and day != now_cn().date():
            notes.append(f"最新快照来自 {day.isoformat()}（非今天或今日尚无快照），as_of 为该拍时间")
        notes.append("sector_flow_tick 仅保留 5 天；更早的盘中轮动序列不可回查")
        if code_filter and total < len(code_filter):
            notes.append(
                f"部分 board_code 在窗口内没有快照：{','.join(sorted(set(code_filter) - {r['board_code'] for r in board_rows}))}"
            )
        fact = {
            "kind": kind,
            "trade_date": day.isoformat(),
            "captured_at": latest_at.isoformat(),
            "base_captured_at": base_at.isoformat(),
            "snapshots": len(times),
            "window_minutes": window_minutes,
            "actual_window_minutes": round(elapsed_minutes, 2),
            "member_source": "sector_flow_tick × sector_member（当前成分）",
            "include_series": include_series,
            "count": total,
            "returned": len(limited),
            "boards": limited,
        }
        return ok(fact, evidence=_ROTATION_EVIDENCE, as_of=latest_at, notes=notes)


# --------------------------------------------------------------------------- 题材次日验证
class GetThemeValidation:
    """题材聚类历史 + 次日验证：昨日涨停今日溢价 / 晋级率 / 炸板率（按题材分组 + 全市场基线）。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(
        self,
        *,
        days: int = 5,
        limit: int = 20,
        theme_filter: str | None = None,
    ) -> ToolResult:
        if not 1 <= days <= 30:
            raise InvalidArgument("days 须在 1–30 之间")
        if not 1 <= limit <= 100:
            raise InvalidArgument("limit 须在 1–100 之间")
        kw = (theme_filter or "").strip().lower()
        today = now_cn().date()

        async with self._repo_scope() as repo:
            recent_dates = await repo.theme_dates_desc(days)  # type: ignore[attr-defined]
            if not recent_dates:
                return missing(
                    "theme_validation.empty",
                    evidence="本地 theme_daily 为空（15:21 themes 采集后才有）",
                    as_of=now_cn(),
                )
            latest_date = recent_dates[0]
            start = recent_dates[-1]
            rows = await repo.theme_rows(start, latest_date)  # type: ignore[attr-defined]
            history_since = await repo.theme_first_date()  # type: ignore[attr-defined]
            kline_dates = await repo.kline_dates_between(start, max(today, latest_date))  # type: ignore[attr-defined]
            zt_rows = await repo.pool_codes_between("zt_pool", start, max(today, latest_date))  # type: ignore[attr-defined]
            zb_rows = await repo.pool_codes_between("zb_pool", start, max(today, latest_date))  # type: ignore[attr-defined]

            selected_rows = [
                row for row in rows if not kw or kw in str(row["theme"]).lower()
            ]
            # 按日期内 limit 截断（theme_rows 已按 trade_date, zt_count desc, theme 排序）
            per_day: dict[date, list[dict[str, Any]]] = defaultdict(list)
            for row in selected_rows:
                per_day[row["trade_date"]].append(row)

            # 需要 kline 的股票：题材成员（全部按天过滤，不只 top limit 的，市场基线要全涨停池）
            # + 涨停池。取全部 rows 的成员以保证 selected_rows 里的 theme 都能算。
            codes: set[str] = set()
            for row in selected_rows:
                codes.update(_theme_codes(row["codes"]))
            for row in zt_rows:
                codes.add(str(row["code"]))
            kline_rows = await repo.kline_rows_for_codes(  # type: ignore[attr-defined]
                sorted(codes), start, max(today, latest_date)
            )

        kline_by_code: dict[str, dict[date, dict[str, Any]]] = defaultdict(dict)
        for row in kline_rows:
            kline_by_code[str(row["code"])][row["trade_date"]] = row
        zt_set: dict[date, set[str]] = defaultdict(set)
        for row in zt_rows:
            zt_set[row["trade_date"]].add(str(row["code"]))
        zb_set: dict[date, set[str]] = defaultdict(set)
        for row in zb_rows:
            zb_set[row["trade_date"]].add(str(row["code"]))

        theme_dates = {row["trade_date"] for row in rows}
        kline_date_set = set(kline_dates)
        date_order = sorted(set(kline_dates) | theme_dates)
        next_date_map: dict[date, date | None] = {}
        for idx, d in enumerate(date_order):
            later = [x for x in date_order[idx + 1 :] if x in kline_date_set]
            next_date_map[d] = later[0] if later else None

        def metrics(codes_list: Iterable[str], day: date) -> dict[str, Any]:
            next_day = next_date_map.get(day)
            unique_codes = list(dict.fromkeys(str(c) for c in codes_list))
            if next_day is None:
                return {
                    "next_trade_date": None,
                    "sample_n": 0,
                    "premium_open_avg": None,
                    "premium_close_avg": None,
                    "premium_high_avg": None,
                    "premium_win_rate": None,
                    "promoted_count": None,
                    "promotion_rate": None,
                    "broken_count": None,
                    "broken_rate": None,
                }
            open_prem: list[float] = []
            close_prem: list[float] = []
            high_prem: list[float] = []
            promoted = 0
            broken = 0
            for code in unique_codes:
                day_bar = kline_by_code.get(code, {}).get(day)
                next_bar = kline_by_code.get(code, {}).get(next_day)
                if day_bar is None or next_bar is None:
                    continue
                base = _f(day_bar.get("close"))
                if base is None or base <= 0:
                    continue
                n_open = _f(next_bar.get("open"))
                n_close = _f(next_bar.get("close"))
                n_high = _f(next_bar.get("high"))
                if n_open is not None:
                    open_prem.append(n_open / base - 1)
                if n_close is not None:
                    close_prem.append(n_close / base - 1)
                if n_high is not None:
                    high_prem.append(n_high / base - 1)
                if code in zt_set.get(next_day, set()):
                    promoted += 1
                if code in zb_set.get(next_day, set()):
                    broken += 1
            n = len(close_prem)
            return {
                "next_trade_date": next_day.isoformat(),
                "sample_n": n,
                "premium_open_avg": round(sum(open_prem) / len(open_prem), 6) if open_prem else None,
                "premium_close_avg": round(sum(close_prem) / len(close_prem), 6) if close_prem else None,
                "premium_high_avg": round(sum(high_prem) / len(high_prem), 6) if high_prem else None,
                "premium_win_rate": (
                    round(sum(1 for v in close_prem if v > 0) / n, 6) if n else None
                ),
                "promoted_count": promoted if n else None,
                "promotion_rate": round(promoted / n, 6) if n else None,
                "broken_count": broken if n else None,
                "broken_rate": round(broken / n, 6) if n else None,
            }

        days_out: list[dict[str, Any]] = []
        for d in sorted(per_day):
            themes_out: list[dict[str, Any]] = []
            for row in per_day[d][:limit]:
                stocks = row["codes"]
                if isinstance(stocks, str):
                    try:
                        stocks = json.loads(stocks)
                    except (TypeError, ValueError):
                        stocks = []
                if not isinstance(stocks, list):
                    stocks = []
                theme_codes = _theme_codes(stocks)
                m = metrics(theme_codes, d)
                themes_out.append(
                    {
                        "theme": row["theme"],
                        "zt_count": int(row["zt_count"] or 0),
                        "max_board": row["max_board"],
                        "board_sum": row["board_sum"],
                        "stocks": stocks,
                        **m,
                    }
                )
            market = metrics(sorted(zt_set.get(d, set())), d)
            market["zt_count"] = len(zt_set.get(d, set()))
            market["zb_count"] = len(zb_set.get(d, set()))
            days_out.append(
                {
                    "trade_date": d.isoformat(),
                    "themes_count": len(per_day[d]),
                    "themes": themes_out,
                    "market": market,
                }
            )

        pending_dates = [
            d.isoformat() for d in sorted(per_day) if next_date_map.get(d) is None
        ]
        notes: list[str] = []
        if pending_dates:
            notes.append(
                "以下交易日尚无次日 K 线：只有题材聚类、无次日验证值（null 不是 0）："
                + ", ".join(pending_dates)
            )
        if kw:
            notes.append(f"theme 过滤：{theme_filter!r}（大小写不敏感子串）；themes_count 为过滤后总数")
        notes.append(
            "炸板率口径 = 当日题材涨停成员在次日进入 zb_pool 的比例；晋级率 = 次日仍在 zt_pool 的比例"
        )
        fact = {
            "latest_theme_date": latest_date.isoformat(),
            "history_since": history_since.isoformat() if history_since else None,
            "pending_dates": pending_dates,
            "days": days,
            "limit_per_day": limit,
            "theme_filter": theme_filter,
            "dates": [d.isoformat() for d in sorted(per_day)],
            "days_detail": days_out,
        }
        return ok(fact, evidence=_THEME_EVIDENCE, as_of=now_cn(), notes=notes)


def _theme_codes(raw: Any) -> list[str]:
    """theme_daily.codes 的元素可能是 {code,...} 或纯 code 字符串；统一取 code。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return []
    if not isinstance(raw, list):
        return []
    codes: list[str] = []
    for entry in raw:
        if isinstance(entry, dict):
            code = entry.get("code")
            if code:
                codes.append(str(code))
        elif entry:
            codes.append(str(entry))
    return codes


# --------------------------------------------------------------------------- 前向收益导出
class GetForwardReturns:
    """前向收益导出：给定代码/板块与信号日期，导出 T+N 收益及汇总，用于验证轮动规则。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(
        self,
        *,
        codes: str,
        asset: str = "stock",
        start_date: date | None = None,
        end_date: date | None = None,
        horizons: str = "1,3,5",
        days: int = 10,
    ) -> ToolResult:
        if asset not in ("stock", "sector"):
            raise InvalidArgument("asset 只能是 stock 或 sector")
        parsed_codes = _parse_codes(codes)
        if not parsed_codes:
            raise InvalidArgument("codes 不能为空（逗号分隔）")
        if len(parsed_codes) > 50:
            raise InvalidArgument("codes 最多 50 个")
        if asset == "stock":
            try:
                parsed_codes = [normalize_code(c) for c in parsed_codes]
            except Exception as exc:
                raise InvalidArgument(f"股票代码非法：{exc}") from exc
        else:
            parsed_codes = [c.upper() for c in parsed_codes]
        try:
            horizon_list = sorted(
                {int(x) for x in str(horizons).replace("，", ",").split(",") if x.strip()}
            )
        except ValueError as exc:
            raise InvalidArgument(f"horizons 必须是逗号分隔的正整数：{horizons!r}") from exc
        if not horizon_list or any(h < 1 or h > 20 for h in horizon_list):
            raise InvalidArgument("horizons 每项须在 1–20 之间")
        if not 1 <= days <= 60:
            raise InvalidArgument("days 须在 1–60 之间")
        max_h = max(horizon_list)
        today = now_cn().date()
        end_bound = end_date or today
        # 信号日期起点：给了 start_date 就用它；否则从 end_bound 往前回溯足够交易日
        window_anchor = start_date or (end_bound - timedelta(days=days * 2 + 20))
        data_end = max(today, end_bound + timedelta(days=max_h * 2 + 10))

        async with self._repo_scope() as repo:
            if asset == "stock":
                dates_all = await repo.forward_kline_dates(window_anchor, data_end)  # type: ignore[attr-defined]
            else:
                dates_all = await repo.forward_sector_dates(window_anchor, data_end)  # type: ignore[attr-defined]
            if not dates_all:
                return missing(
                    "forward_return.empty",
                    evidence="所选区间内本地没有交易日数据（kline_daily / sector_flow_daily）",
                    as_of=now_cn(),
                )
            # 信号日期：<= end_bound；默认取最近 days 个
            eligible = [d for d in dates_all if d <= end_bound]
            if start_date is not None:
                signal_dates = [d for d in eligible if d >= start_date]
            else:
                signal_dates = eligible[-days:]
            if not signal_dates:
                return missing(
                    "forward_return.empty_dates",
                    evidence="所选信号日期区间内没有交易日",
                    as_of=now_cn(),
                )
            fetch_start = min(signal_dates)
            if asset == "stock":
                raw_rows = await repo.forward_kline_rows(parsed_codes, fetch_start, dates_all[-1])  # type: ignore[attr-defined]
            else:
                raw_rows = await repo.forward_sector_rows(parsed_codes, fetch_start, dates_all[-1])  # type: ignore[attr-defined]

        key_name = "code" if asset == "stock" else "board_code"
        by_key: dict[str, dict[date, float]] = defaultdict(dict)
        for row in raw_rows:
            close = _f(row.get("close"))
            if close is not None:
                by_key[str(row[key_name])][row["trade_date"]] = close
        date_index = {d: idx for idx, d in enumerate(dates_all)}

        out_rows: list[dict[str, Any]] = []
        stats: dict[str, list[float]] = {f"{h}d": [] for h in horizon_list}
        for code in parsed_codes:
            closes = by_key.get(code, {})
            for sig_day in signal_dates:
                base = closes.get(sig_day)
                if base is None or base <= 0:
                    continue
                sig_idx = date_index[sig_day]
                fwd: dict[str, float | None] = {}
                for h in horizon_list:
                    label = f"{h}d"
                    target_idx = sig_idx + h
                    if target_idx >= len(dates_all):
                        fwd[label] = None
                        continue
                    target_day = dates_all[target_idx]
                    target_close = closes.get(target_day)
                    if target_close is None:
                        fwd[label] = None
                        continue
                    ret = round(target_close / base - 1, 6)
                    fwd[label] = ret
                    stats[label].append(ret)
                out_rows.append(
                    {"code": code, "trade_date": sig_day.isoformat(), "close": round(base, 3), "forward": fwd}
                )

        if not out_rows:
            return missing(
                "forward_return.no_samples",
                evidence="给定代码在信号日期内没有收盘价（代码不存在/停牌/区间无数据）",
                as_of=now_cn(),
            )
        summary: dict[str, dict[str, Any]] = {}
        for label, vals in stats.items():
            if not vals:
                summary[label] = {"n": 0, "mean": None, "median": None, "win_rate": None, "max": None, "min": None}
                continue
            summary[label] = {
                "n": len(vals),
                "mean": round(statistics.fmean(vals), 6),
                "median": round(statistics.median(vals), 6),
                "win_rate": round(sum(1 for v in vals if v > 0) / len(vals), 6),
                "max": round(max(vals), 6),
                "min": round(min(vals), 6),
            }
        by_code: dict[str, dict[str, Any]] = {}
        for code in parsed_codes:
            code_rows = [r for r in out_rows if r["code"] == code]
            if not code_rows:
                continue
            code_summary: dict[str, Any] = {"samples": len(code_rows)}
            for h in horizon_list:
                label = f"{h}d"
                vals = [r["forward"][label] for r in code_rows if r["forward"].get(label) is not None]
                code_summary[label] = {
                    "n": len(vals),
                    "mean": round(statistics.fmean(vals), 6) if vals else None,
                    "win_rate": round(sum(1 for v in vals if v > 0) / len(vals), 6) if vals else None,
                }
            by_code[code] = code_summary

        notes: list[str] = []
        if asset == "stock":
            notes.append("stock 用 kline_daily 原始收盘价（adj_* 为空则不复权），不处理分红送转；如需复权口径请按单票自行核对")
        if any(day == today for day in signal_dates):
            notes.append("最新信号日若为今天，未来 1/3/5 日收益尚未产生，对应 null（不是 0）")
        fact = {
            "asset": asset,
            "codes": parsed_codes,
            "horizons": horizon_list,
            "start_date": min(signal_dates).isoformat(),
            "end_date": max(signal_dates).isoformat(),
            "data_end": dates_all[-1].isoformat(),
            "signal_dates": [d.isoformat() for d in signal_dates],
            "samples": len(out_rows),
            "summary": summary,
            "by_code": by_code,
            "rows": out_rows,
        }
        return ok(fact, evidence=_FORWARD_EVIDENCE, as_of=now_cn(), notes=notes)
