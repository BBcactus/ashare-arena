"""采集落库 CLI：把 marketdata 读接口的数据写进本地库。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.sync_marketdata --what pools,lhb,sector,index
    .venv/Scripts/python.exe -m scripts.sync_marketdata --what lhb --date 2026-11-18
    .venv/Scripts/python.exe -m scripts.sync_marketdata --what index --index sh --index hs300
    .venv/Scripts/python.exe -m scripts.sync_marketdata --what margin --margin-days 30   # 窗口外回补

`--what` 取值：`pools`（涨停/炸板/跌停）、`reasons`（同花顺涨停原因）、`lhb`（龙虎榜+席位）、`sector`（板块资金流）、
`sector-flow`（板块资金流历史回填）、`members`（板块成分股）、`index`（指数全历史日线）、
`emotion`（盘面情绪日表）、`flows`（个股资金流）、`themes`（题材标签+题材榜）、`minute`（5 分钟线）、
`seal`（封单快照）、`kline`（个股日线回补最近 30 天，只补缺）、
`overseas`（10 条外盘指数日线）、`margin`（两融最近 5 个交易日逐行 upsert）、`pool-flow`（按同交易日已落库数据重算池内资金流）、
`float-shares`（全市场证券主数据 + 流通股本 → `securities`：新股拿到真实上市日才插入，已有行
刷新名称/市场/板块/ST、只补 NULL 上市日、刷 `float_shares`；`securities` 是同一任务的规范别名）、
`security-status`（盘前风险警示板 ST 快照 → `securities.is_st`，完整列表时才清 false）。
默认全跑（不含 flows/themes/minute/seal/kline，它们按池子/全市场逐只取，单独触发更合适；
`overseas`/`margin`/`pool-flow`/`float-shares` 也不在默认里：外盘与大表重刷代价高、
流通股本是日更主数据，交给调度或单独触发）。
每个用例自己 commit，互不影响。

采集编排已搬到 `app.marketdata.application.sync_runner`，供 CLI 与 API（数据健康闭环修复）共用；
本脚本只保留参数解析与容器生命周期。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import date
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.core.config import settings
from app.marketdata.application.sync_runner import (
    ALL_WHAT,
    DAILY_TABLE_WHAT,
    DEFAULT_INDEXES,
    EXTRA_WHAT,
    KLINE_WHAT,
    run_sync,
)
from app.marketdata.infrastructure.container import MarketDataContainer
from app.shared.infra.db import session_scope


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="marketdata 采集落库")
    parser.add_argument(
        "--what",
        default=",".join(ALL_WHAT),
        help=(
            "逗号分隔：pools,lhb,sector,sector-flow,members,index,emotion,flows,themes,"
            "minute,seal,kline,float-shares,securities,security-status"
        ),
    )
    parser.add_argument("--date", default=None, help="交易日 YYYY-MM-DD（pools/lhb/sector 用）")
    parser.add_argument(
        "--board", action="append", default=None, help="板块代码（BKxxxx），可重复；默认取本地清单"
    )
    parser.add_argument(
        "--index",
        action="append",
        default=None,
        help=f"指数代码，可重复；默认全部 {DEFAULT_INDEXES}",
    )
    parser.add_argument(
        "--margin-days",
        type=int,
        default=5,
        help=(
            "两融回补窗口（交易日数，1–30）：默认 5；窗口外历史回补用更大值，"
            "上游 pageSize 上限 30（见 docs/data-bootstrap.md）"
        ),
    )
    return parser.parse_args(argv)


async def _run(args: argparse.Namespace) -> int:
    what = [item.strip() for item in args.what.split(",") if item.strip()]
    known = (*ALL_WHAT, *EXTRA_WHAT, *KLINE_WHAT, *DAILY_TABLE_WHAT)
    unknown = [item for item in what if item not in known]
    if unknown:
        print(f"未知 --what: {unknown}", file=sys.stderr)
        return 2
    trade_date = date.fromisoformat(args.date) if args.date else None
    indexes = tuple(args.index) if args.index else DEFAULT_INDEXES
    if not 1 <= args.margin_days <= 30:
        print(
            f"--margin-days 必须在 1–30 之间（上游 pageSize 上限 30），收到 {args.margin_days}",
            file=sys.stderr,
        )
        return 2

    container = MarketDataContainer(settings)
    await container.start()
    try:
        results = await run_sync(
            container,
            what,
            session_scope=session_scope,
            trade_date=trade_date,
            indexes=indexes,
            boards=args.board,
            margin_days=args.margin_days,
        )
    finally:
        await container.stop()
    for name, payload in results.items():
        print(f"== {name}: {'OK' if payload.get('fact') else 'GAP'} "
              f"{json.dumps(payload.get('fact') or payload.get('gap'), ensure_ascii=False)}")
    failed = [name for name, payload in results.items() if payload.get("fact") is None]
    print(f"完成 {len(results) - len(failed)}/{len(results)}，gap: {failed or '无'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return asyncio.run(_run(_parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
