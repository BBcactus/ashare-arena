"""采集落库 CLI：把 marketdata 读接口的数据写进本地库。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.sync_marketdata --what pools,lhb,sector,index
    .venv/Scripts/python.exe -m scripts.sync_marketdata --what lhb --date 2026-11-18
    .venv/Scripts/python.exe -m scripts.sync_marketdata --what index --index sh --index hs300

`--what` 取值：`pools`（涨停/炸板/跌停）、`reasons`（同花顺涨停原因）、`lhb`（龙虎榜+席位）、`sector`（板块资金流）、
`sector-flow`（板块资金流历史回填）、`members`（板块成分股）、`index`（指数全历史日线）。默认全跑。每个用例自己 commit，互不影响。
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
from app.marketdata.application.sync import (
    SyncIndexKline,
    SyncLhb,
    SyncPools,
    SyncSectorDaily,
    SyncSectorFlowHistory,
    SyncSectorMembers,
    SyncZtReasons,
)
from app.marketdata.infrastructure.container import MarketDataContainer
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import now_cn

ALL_WHAT = ("pools", "reasons", "lhb", "sector", "sector-flow", "members", "index")
DEFAULT_INDEXES = ("sh", "sz", "cyb", "kc50", "bj50", "hs300")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="marketdata 采集落库")
    parser.add_argument("--what", default=",".join(ALL_WHAT), help="逗号分隔：pools,lhb,sector,sector-flow,members,index")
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
    return parser.parse_args(argv)


async def _run(args: argparse.Namespace) -> int:
    what = [item.strip() for item in args.what.split(",") if item.strip()]
    unknown = [item for item in what if item not in ALL_WHAT]
    if unknown:
        print(f"未知 --what: {unknown}", file=sys.stderr)
        return 2
    trade_date = date.fromisoformat(args.date) if args.date else None
    indexes = tuple(args.index) if args.index else DEFAULT_INDEXES

    container = MarketDataContainer(settings)
    await container.start()
    results: dict[str, dict] = {}
    try:
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            tasks: list[tuple[str, ToolResult]] = []
            if "pools" in what:
                tasks.append(("pools", await SyncPools(container.eastmoney, repo).execute(trade_date=trade_date)))
            if "reasons" in what:
                day = trade_date or now_cn().date()
                tasks.append(("reasons", await SyncZtReasons(container.ths, repo).execute(day)))
            if "lhb" in what:
                tasks.append(("lhb", await SyncLhb(container.eastmoney, repo).execute(trade_date=trade_date)))
            if "sector" in what:
                tasks.append(("sector", await SyncSectorDaily(container.eastmoney, repo).execute(trade_date=trade_date)))
            if "sector-flow" in what:
                tasks.append((
                    "sector-flow",
                    await SyncSectorFlowHistory(container.eastmoney, repo).execute(
                        board_codes=args.board
                    ),
                ))
            if "members" in what:
                tasks.append((
                    "members",
                    await SyncSectorMembers(container.eastmoney, repo).execute(board_codes=args.board),
                ))
            if "index" in what:
                for index in indexes:
                    result = await SyncIndexKline(container.kline_port, repo).execute(index)
                    tasks.append((f"index:{index}", result))
            for name, result in tasks:
                payload = result.to_dict()
                results[name] = payload
                print(f"== {name}: {'OK' if payload.get('fact') else 'GAP'} "
                      f"{json.dumps(payload.get('fact') or payload.get('gap'), ensure_ascii=False)}")
    finally:
        await container.stop()
    failed = [name for name, payload in results.items() if payload.get("fact") is None]
    print(f"\n完成 {len(results) - len(failed)}/{len(results)}，gap: {failed or '无'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return asyncio.run(_run(_parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
