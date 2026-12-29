"""用同花顺涨停原因回填题材榜（`stock_theme` + `theme_daily`）。

背景（2026-12-04 现场）：个股题材只从东财 `stock/get`（f129 概念串）采集，
东财封禁期间天天 `all_sources_failed`，`stock_theme` 从未写入过，`theme_daily`
因此全表为空，题材页整片空白。而 `zt_reason`（同花顺涨停原因 + tags）一直有数，
口径又和题材榜一致（题材榜只统计当日涨停股），所以用它重建：
`zt_reason.tags` → `stock_theme` → `rebuild_theme_daily` 的涨停池交集聚合。

与 sync 任务里的兜底走同一套 SQL（`rebuild_stock_themes_from_reasons`），重复跑按
主键覆盖，幂等。

用法（在 `backend/` 下）：
    python -m scripts.backfill_theme_daily                    # dry run：列出将处理的日期
    python -m scripts.backfill_theme_daily --since 2026-11-01 # 指定起点
    python -m scripts.backfill_theme_daily --since 2026-11-01 --apply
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

from app.marketdata.infrastructure.container import market_repo_scope
from app.marketdata.infrastructure.models import ZtReason
from app.shared.infra.db import dispose_engine, session_scope
from app.shared.kernel.time import now_utc


def _parse_day(text: str) -> date:
    return datetime.strptime(text, "%Y-%m-%d").date()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="用涨停原因回填题材榜")
    parser.add_argument("--since", default=None, help="起点交易日 YYYY-MM-DD（含）")
    parser.add_argument("--until", default=None, help="终点交易日 YYYY-MM-DD（含）")
    parser.add_argument(
        "--apply", action="store_true", help="真正写库；不加时只列日期（默认 dry run）"
    )
    return parser.parse_args(argv)


async def _resolve_days(args: argparse.Namespace) -> list[date]:
    async with session_scope() as session:
        stmt = select(ZtReason.trade_date, func.count()).group_by(ZtReason.trade_date)
        if args.since:
            stmt = stmt.where(ZtReason.trade_date >= _parse_day(args.since))
        if args.until:
            stmt = stmt.where(ZtReason.trade_date <= _parse_day(args.until))
        rows = (await session.execute(stmt.order_by(ZtReason.trade_date))).all()
    return [day for day, n in rows if n]


async def _run(args: argparse.Namespace) -> int:
    days = await _resolve_days(args)
    if not days:
        print("没有可用的涨停原因日期，什么都不做")
        return 0
    print(f"涨停原因覆盖 {len(days)} 个交易日：{days[0]} … {days[-1]}")
    if not args.apply:
        print("dry run：加 --apply 才会写库")
        return 0

    total_reasons = 0
    total_daily = 0
    async with market_repo_scope() as repo:
        for day in days:
            ingested_at = now_utc()
            written = await repo.rebuild_stock_themes_from_reasons(
                day, ingested_at=ingested_at
            )
            daily = await repo.rebuild_theme_daily(day, ingested_at=ingested_at)
            await repo.commit()
            total_reasons += written
            total_daily += daily
            print(f"  {day}：stock_theme {written} 行，theme_daily {daily} 行")
    print(f"完成：stock_theme 共 {total_reasons} 行，theme_daily 共 {total_daily} 行")
    return 0


async def _main(args: argparse.Namespace) -> int:
    try:
        return await _run(args)
    finally:
        await dispose_engine()


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_main(_parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
