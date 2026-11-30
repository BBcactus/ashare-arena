"""回填龙虎榜席位画像（`lhb_seat_stats` + 别名画像标签）。

与每日 job 走同一条链路（`RefreshLhbSeatStats`），按 `(seat_code, as_of_date)`
幂等 upsert；重复跑同一段日期不会多出行。

用法（在 `backend/` 下）：
    python -m scripts.backfill_lhb_seat_stats                      # dry run：只算不写
    python -m scripts.backfill_lhb_seat_stats --since 2026-11-19   # dry run 指定起点
    python -m scripts.backfill_lhb_seat_stats --since 2026-11-19 --apply

`--since` 省略时从 `lhb_seat_stats` 已有最新日期开始（没有画像则从龙虎榜最早日期）；
`--until` 省略时取 `lhb_seat` 的最新交易日。`--window-days` 默认 90，与 job 一致。
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import date, datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import func, select

from app.marketdata.application.refresh_seat_stats import RefreshLhbSeatStats
from app.marketdata.infrastructure.container import market_repo_scope
from app.marketdata.infrastructure.models import LhbSeat, LhbSeatStats
from app.shared.infra.db import dispose_engine, session_scope


def _parse_day(text: str) -> date:
    return datetime.strptime(text, "%Y-%m-%d").date()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="回填龙虎榜席位画像")
    parser.add_argument("--since", default=None, help="起点交易日 YYYY-MM-DD（含）")
    parser.add_argument("--until", default=None, help="终点交易日 YYYY-MM-DD（含）")
    parser.add_argument("--window-days", type=int, default=90, help="聚合窗口（自然日）")
    parser.add_argument(
        "--apply", action="store_true", help="真正写库；不加时只算不写（默认 dry run）"
    )
    return parser.parse_args(argv)


async def _load_days(
    *, since: date | None, until: date | None
) -> tuple[list[date], date | None]:
    async with session_scope() as session:
        latest_seat = (
            await session.execute(select(func.max(LhbSeat.trade_date)))
        ).scalar()
        if until is None:
            until = latest_seat
        if since is None:
            latest_stats = (
                await session.execute(select(func.max(LhbSeatStats.as_of_date)))
            ).scalar()
            since = latest_stats or latest_seat
        if since is None or until is None:
            return [], None
        days = (
            await session.execute(
                select(LhbSeat.trade_date)
                .where(
                    LhbSeat.trade_date >= since,
                    LhbSeat.trade_date <= until,
                )
                .distinct()
                .order_by(LhbSeat.trade_date)
            )
        ).scalars().all()
        return list(days), until


async def _run(*, apply: bool, since: date | None, until: date | None, window_days: int) -> int:
    try:
        return await _backfill(
            apply=apply, since=since, until=until, window_days=window_days
        )
    finally:
        # 与查询在同一个事件循环里释放连接池，避免 asyncpg "Event loop is closed" 噪声
        await dispose_engine()


async def _backfill(
    *, apply: bool, since: date | None, until: date | None, window_days: int
) -> int:
    days, latest = await _load_days(since=since, until=until)
    if not days:
        print("lhb_seat 没有可回填的交易日，无事可做")
        return 0

    print(
        f"{'回填' if apply else 'dry run'}：{days[0]} ~ {days[-1]} 共 {len(days)} 个交易日"
        f"（窗口 {window_days} 天，最新龙虎榜 {latest}）"
    )
    refresh = RefreshLhbSeatStats(market_repo_scope)
    total_seats = 0
    total_written = 0
    failed: list[date] = []
    for index, day in enumerate(days):
        # 别名画像只需要按最新一天刷新一次；中间日期只写席位统计，省重复计算。
        result = await refresh.execute(
            as_of=day,
            window_days=window_days,
            write=apply,
            refresh_profiles=index == len(days) - 1,
        )
        payload = result.to_dict()
        if result.gap:
            failed.append(day)
            print(f"  {day}  gap: {result.gap}")
            continue
        fact = payload.get("fact") or {}
        seats = int(fact.get("seats") or 0)
        written = int(fact.get("stats_written") or 0)
        total_seats += seats
        total_written += written
        suffix = f"写入 {written} 行" if apply else "未写库"
        print(f"  {day}  席位 {seats}，{suffix}")

    print(
        f"完成：{len(days) - len(failed)}/{len(days)} 个交易日，"
        f"共 {total_seats} 条席位统计"
        + (f"，写入 {total_written} 行" if apply else "（dry run，未写库）")
    )
    if failed:
        print(f"失败/空数据：{', '.join(day.isoformat() for day in failed)}")
        return 1
    if not apply:
        print("dry run: nothing written; re-run with --apply to write")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    since = _parse_day(args.since) if args.since else None
    until = _parse_day(args.until) if args.until else None
    if since and until and since > until:
        print("--since 不能晚于 --until")
        return 2
    return asyncio.run(
        _run(apply=args.apply, since=since, until=until, window_days=args.window_days)
    )


if __name__ == "__main__":
    raise SystemExit(main())
