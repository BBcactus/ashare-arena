"""S8 选股性能基准：5931 只 × 10 条件 × `order_by vol_mult_20 desc`。

门禁：P95 < 3s（10 次实测）。基准走和线上完全相同的链路（`ScreenQuery` +
`SqlScreenMarket`），不是裸 SQL；每次执行都重新装载一次横截面，含物化表读与
截面排名计算，因此数字可以直接当「一次 screen_query 调用」的时延。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.bench_screen
    .venv/Scripts/python.exe -m scripts.bench_screen --runs 10 --limit 50
"""
from __future__ import annotations

import argparse
import asyncio
import math
import statistics
import sys
import time
from datetime import date, datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.analysis.application.screen_query import ScreenQuery
from app.analysis.infrastructure.screen_repository import SqlScreenMarket
from app.shared.infra.db import session_scope

#: 10 个条件：属性/行情/P1 指标各覆盖，模拟 agent 的典型组合筛选。
CONDITIONS = {
    "and": [
        {"field": "board", "op": "in", "value": ["main", "gem"]},
        {"field": "is_st", "op": "=", "value": False},
        {"field": "is_suspended", "op": "=", "value": False},
        {"field": "list_days", "op": ">", "value": 120},
        {"field": "vol_mult_20", "op": "between", "value": [1.2, 6.0]},
        {"field": "box_amp_20", "op": "<", "value": 0.25},
        {"field": "change_pct_20d", "op": ">", "value": 0},
        {"field": "ma5", "op": ">", "value": 0},
        {"field": "turnover_rate", "op": "between", "value": [0.005, 0.4]},
        {"field": "box_days_20", "op": ">=", "value": 3},
    ]
}


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


async def _run(*, trade_date: date | None, runs: int, limit: int) -> int:
    payload = {
        "trade_date": trade_date.isoformat() if trade_date else None,
        "where": CONDITIONS,
        "order_by": [{"field": "vol_mult_20", "dir": "desc"}],
        "include": ["vol_mult_20", "box_amp_20", "box_days_20", "rank_vol_mult_20"],
        "limit": limit,
    }
    async with session_scope() as session:
        query = ScreenQuery(SqlScreenMarket(session))
        warmup = await query.execute(payload)
        print(
            f"universe={warmup.fact['universe_count']} "
            f"matched={warmup.fact['matched_count']} "
            f"trade_date={warmup.fact['trade_date']}"
        )
        samples: list[float] = []
        for index in range(runs):
            started = time.perf_counter()
            result = await query.execute(payload)
            elapsed = (time.perf_counter() - started) * 1000
            samples.append(elapsed)
            print(f"  run {index + 1:>2}: {elapsed:8.1f} ms  items={len(result.fact['items'])}")
    p95 = _p95(samples)
    print(
        f"runs={runs} median={statistics.median(samples):.1f} ms "
        f"p95={p95:.1f} ms max={max(samples):.1f} ms  gate=<3000ms "
        f"{'PASS' if p95 < 3000 else 'FAIL'}"
    )
    return 0 if p95 < 3000 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument(
        "--date",
        type=lambda text: datetime.strptime(text, "%Y-%m-%d").date(),
        default=None,
        help="扫描日（缺省=最新交易日）",
    )
    args = parser.parse_args()
    return asyncio.run(_run(trade_date=args.date, runs=args.runs, limit=args.limit))


if __name__ == "__main__":
    raise SystemExit(main())
