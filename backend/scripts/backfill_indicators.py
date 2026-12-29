"""把 `fact_indicator_daily` 补到今天（S8 P1 指标物化的手动入口）。

日常增量由 `system/application/scheduler.py` 的 `indicator` 任务在 15:32 跑
（日线 15:30 就绪后）。本脚本管三件事：首启回填（默认 60 个交易日）、指定日重算、
盘点当日物化覆盖。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.backfill_indicators                 # 只盘点
    .venv/Scripts/python.exe -m scripts.backfill_indicators --apply         # 首启回填 60 天
    .venv/Scripts/python.exe -m scripts.backfill_indicators --apply --days 5
    .venv/Scripts/python.exe -m scripts.backfill_indicators --apply --date 2026-12-09 --days 1

幂等：按 `(trade_date, code)` 覆盖写，重跑只刷新不重复；恒返回当日 `data_version`。
回滚：`alembic downgrade -1` 删表，重跑本脚本即可重建（数据可完全由 kline_daily 复算）。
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

from app.analysis.application.materialize_indicators import (
    FIRST_RUN_BACKFILL_DAYS,
    MaterializeIndicators,
)
from app.analysis.infrastructure.indicator_repository import SqlIndicatorStore
from app.analysis.infrastructure.indicator_table import FACT_INDICATOR
from app.shared.infra.db import session_scope


def _parse_day(text: str) -> date:
    return datetime.strptime(text, "%Y-%m-%d").date()


async def _run(*, apply: bool, day: date | None, days: int) -> int:
    async with session_scope() as session:
        if not apply:
            latest = await session.scalar(select(func.max(FACT_INDICATOR.c.trade_date)))
            covered = await session.scalar(
                select(func.count(func.distinct(FACT_INDICATOR.c.trade_date)))
            )
            rows = await session.scalar(select(func.count()).select_from(FACT_INDICATOR))
            print(
                f"[dry-run] fact_indicator_daily: 最新 {latest or '空'} / "
                f"覆盖 {covered or 0} 个交易日 / {rows or 0} 行"
            )
            print(
                f"[dry-run] 要写库请加 --apply；首启建议 --apply --days {FIRST_RUN_BACKFILL_DAYS}"
            )
            return 0
        result = await MaterializeIndicators(SqlIndicatorStore(session)).execute(
            trade_date=day,
            days=days,
            backfill_days=FIRST_RUN_BACKFILL_DAYS,
        )
    print(result.to_dict())
    return 0 if result.fact else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="写库（缺省只盘点）")
    parser.add_argument("--date", type=_parse_day, default=None, help="目标交易日（缺省=最新）")
    parser.add_argument(
        "--days",
        type=int,
        default=FIRST_RUN_BACKFILL_DAYS,
        help=f"从目标日往前算几天（默认 {FIRST_RUN_BACKFILL_DAYS}）",
    )
    args = parser.parse_args()
    return asyncio.run(_run(apply=args.apply, day=args.date, days=args.days))


if __name__ == "__main__":
    raise SystemExit(main())
