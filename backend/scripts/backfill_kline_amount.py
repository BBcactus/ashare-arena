"""补 `kline_daily` 的存量 amount 空洞（P5.4 扩范围）。

`upsert_kline_daily` 的默认 `ON CONFLICT ... DO UPDATE SET amount=excluded.amount
WHERE amount IS NULL` 只在「同一段日期被重新回补」时生效；历史行如果源侧当时
没给成交额（混源回补时先写进来的腾讯行是典型），之后不会再被碰到。这个脚本
就是那条显式路径：按代码取 `[min, max]` 区间，只把命中空洞的 bar 交给默认
upsert 补 amount。

**触发条件**（同时满足）：

- `amount IS NULL`；
- `volume > 0 AND close > 0`（OHLC 正常，不是「缺数据当 0」的坏占位——那种走
  当日快照的 `repair_zero` 路径）；
- 上游这次能给出非空 `amount`（腾讯日线恒 NULL，只有东财/新浪等源能补）。

**幂等**：补过的行 `amount` 非空，默认 upsert 的 `WHERE amount IS NULL` 不再命中；
`OHLC / volume / change_pct / source` 都不动。重复跑安全，可随时 Ctrl-C 重跑。

`source` 语义：补 amount 是跨源混合（OHLC 来自原来源，amount 来自当前源），
但**不改行的 `source`**——`source` 记录的是整行主列的真实来源，不用
`mixed-backfill` 之类的兜底值冒充；新数据仍由各 `upsert_*` 写真实源。

用法（在 `backend/` 下）：

    python -m scripts.backfill_kline_amount --dry-run
    python -m scripts.backfill_kline_amount --from 2026-11-30 --to 2026-12-01
    python -m scripts.backfill_kline_amount --codes 600000,000001 --throttle 0.3
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.core.config import settings
from app.marketdata.infrastructure.container import MarketDataContainer
from app.marketdata.infrastructure.provenance import resolve_source
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_cn

#: 单只请求之间的节流（秒）。与现有采集器同一档，避免把上游打急。
DEFAULT_THROTTLE = 0.9


def _parse_day(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="补 kline_daily 的存量 amount 空洞（只补 amount）")
    parser.add_argument("--from", dest="start", type=_parse_day, help="起始交易日 YYYY-MM-DD")
    parser.add_argument("--to", dest="end", type=_parse_day, help="结束交易日 YYYY-MM-DD")
    parser.add_argument("--codes", default=None, help="逗号分隔的 6 位代码；默认全部")
    parser.add_argument("--dry-run", action="store_true", help="只打印空洞统计，不发请求不写库")
    parser.add_argument(
        "--throttle", type=float, default=DEFAULT_THROTTLE, help=f"单只节流秒数，默认 {DEFAULT_THROTTLE}"
    )
    args = parser.parse_args(argv)
    if args.start and args.end and args.start > args.end:
        parser.error("--from 不能晚于 --to")
    if args.throttle < 0:
        parser.error("--throttle 不能为负")
    return args


async def backfill(
    *,
    start: date | None = None,
    end: date | None = None,
    codes: list[str] | None = None,
    dry_run: bool = False,
    throttle: float = DEFAULT_THROTTLE,
) -> dict:
    """扫描 amount 空洞并逐只回补；返回统计（dry-run 只统计不写）。"""
    container = MarketDataContainer(settings)
    await container.start()
    try:
        if container.daily_kline_port is None:
            return {"error": "未配置日线源（DAILY_KLINE）", "codes": 0, "rows": 0, "written": 0}
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            gaps = await repo.kline_amount_gap_dates(
                beg=start, end=end, codes=codes
            )
            stats: dict[str, Any] = {
                "codes": len(gaps),
                "rows": sum(len(dates) for dates in gaps.values()),
                "written": 0,
                "empty": 0,
                "failed": [],
            }
            if dry_run:
                return stats
            for code, dates in gaps.items():
                try:
                    bars = await container.daily_kline_port.get_daily_kline(
                        code, min(dates), max(dates)
                    )
                except Exception as exc:  # noqa: BLE001 — 单只失败不中断整轮，记下来重跑
                    stats["failed"].append(f"{code}:{type(exc).__name__}")
                    await asyncio.sleep(throttle)
                    continue
                wanted = set(dates)
                fill = [
                    bar
                    for bar in bars
                    if bar.trade_date in wanted and bar.amount is not None
                ]
                if fill:
                    stats["written"] += await repo.upsert_kline_daily(
                        fill, ingested_at=now_cn(), source=resolve_source()
                    )
                    await session.commit()
                else:
                    stats["empty"] += 1
                await asyncio.sleep(throttle)
            return stats
    finally:
        await container.stop()


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    codes = (
        [item.strip() for item in args.codes.split(",") if item.strip()]
        if args.codes
        else None
    )
    stats = asyncio.run(
        backfill(
            start=args.start,
            end=args.end,
            codes=codes,
            dry_run=args.dry_run,
            throttle=args.throttle,
        )
    )
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    if stats.get("error"):
        return 2
    return 0 if not stats["failed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
