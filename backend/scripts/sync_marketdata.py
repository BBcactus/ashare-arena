"""采集落库 CLI：把 marketdata 读接口的数据写进本地库。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.sync_marketdata --what pools,lhb,sector,index
    .venv/Scripts/python.exe -m scripts.sync_marketdata --what lhb --date 2026-11-18
    .venv/Scripts/python.exe -m scripts.sync_marketdata --what index --index sh --index hs300

`--what` 取值：`pools`（涨停/炸板/跌停）、`reasons`（同花顺涨停原因）、`lhb`（龙虎榜+席位）、`sector`（板块资金流）、
`sector-flow`（板块资金流历史回填）、`members`（板块成分股）、`index`（指数全历史日线）、
`emotion`（盘面情绪日表）、`flows`（个股资金流）、`themes`（题材标签+题材榜）、`minute`（5 分钟线）、
`seal`（封单快照）。默认全跑（不含 flows/themes/minute/seal，它们按池子逐只取，单独触发更合适）。
每个用例自己 commit，互不影响。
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

from sqlalchemy import column, select, table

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
from app.marketdata.application.sync_extras import (
    SyncEmotion,
    SyncMinuteBars,
    SyncSealSnapshot,
    SyncStockFlows,
    SyncStockThemes,
    pool_universe,
)
from app.marketdata.infrastructure.container import MarketDataContainer
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import now_cn

ALL_WHAT = ("pools", "reasons", "lhb", "sector", "sector-flow", "members", "index", "emotion")
EXTRA_WHAT = ("flows", "themes", "minute", "seal")
DEFAULT_INDEXES = ("sh", "sz", "cyb", "kc50", "bj50", "hs300")


#: 自选 / 持仓的只读投影（跨域不 import 对方 ORM 模型，见 _holder_codes）
_WATCH_ITEM = table("watch_item", column("code"))
_POSITION = table("oms_position", column("code"), column("qty_total"))


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="marketdata 采集落库")
    parser.add_argument(
        "--what",
        default=",".join(ALL_WHAT),
        help="逗号分隔：pools,lhb,sector,sector-flow,members,index,emotion,flows,themes,minute,seal",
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
    return parser.parse_args(argv)


async def _holder_codes(session) -> list[str]:
    """自选 + 持仓（`qty_total > 0`）的代码：只读投影。

    `watch_item` 归 agent 域、`oms_position` 归 trading 域，跨域刻意不 import 对方的
    ORM 模型，只按表名取列（与 `shared/events/infrastructure/directory.py` 同口径）。
    用户点开个股详情看的往往是这两类票，池子并集覆盖不到它们，历史分时就会缺。
    """
    watched = (await session.execute(select(_WATCH_ITEM.c.code))).scalars().all()
    held = (
        await session.execute(select(_POSITION.c.code).where(_POSITION.c.qty_total > 0))
    ).scalars().all()
    return [str(code).strip() for code in (*watched, *held) if code]


async def _universe(
    container: MarketDataContainer,
    trade_date: date | None,
    *,
    extra: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """池子并集：涨停 ∪ 炸板 ∪ 跌停 ∪ 强势股 ∪ 自选持仓（flows/themes/minute 的默认股票池）。"""
    from app.shared.kernel.time import now_cn as _now

    target = trade_date or _now().date()
    buckets = {}
    for name in ("zt", "zb", "dt"):
        try:
            result = await getattr(container, f"get_{name}_pool").execute(trade_date=target)
        except Exception:  # noqa: BLE001 - 单个池子失败不拖垮整体
            result = None
        fact = getattr(result, "fact", None) if result is not None else None
        buckets[name] = (fact or {}).get("stocks", []) if isinstance(fact, dict) else []
    try:
        sprint = await container.get_sprint_pool.execute()
        sprint_rows = (sprint.fact or {}).get("stocks", []) if isinstance(sprint.fact, dict) else []
    except Exception:  # noqa: BLE001
        sprint_rows = []
    return pool_universe(
        buckets.get("zt"),
        buckets.get("zb"),
        buckets.get("dt"),
        sprint_rows,
        extra=extra,
    )


async def run_sync(
    container: MarketDataContainer,
    what: list[str],
    *,
    session_scope,
    trade_date: date | None = None,
    indexes: tuple[str, ...] = DEFAULT_INDEXES,
    boards: list[str] | None = None,
    universe: list[str] | None = None,
) -> dict[str, dict]:
    """按 `what` 跑采集，返回 {任务名: 结果 payload}。调用方负责 container 生命周期。"""
    results: dict[str, dict] = {}
    async with session_scope() as session:
        repo = SqlSyncRepository(session)
        tasks: list[tuple[str, ToolResult]] = []
        if universe is None and any(kind in what for kind in EXTRA_WHAT):
            universe = await _universe(
                container, trade_date, extra=await _holder_codes(session)
            )
        universe = universe or []
        if "emotion" in what:
            tasks.append(("emotion", await SyncEmotion(container.get_emotion, repo).execute(trade_date=trade_date)))
        if "flows" in what:
            tasks.append(("flows", await SyncStockFlows(container.eastmoney, repo).execute(universe, trade_date=trade_date)))
        if "themes" in what:
            tasks.append(("themes", await SyncStockThemes(container.eastmoney, repo).execute(universe, trade_date=trade_date)))
        if "minute" in what:
            tasks.append(("minute", await SyncMinuteBars(container.eastmoney, repo).execute(universe, trade_date=trade_date)))
        if "seal" in what:
            tasks.append(("seal", await SyncSealSnapshot(container.snapshot_port, repo).execute(trade_date=trade_date)))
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
                await SyncSectorFlowHistory(container.eastmoney, repo).execute(board_codes=boards),
            ))
        if "members" in what:
            tasks.append((
                "members",
                await SyncSectorMembers(container.eastmoney, repo).execute(board_codes=boards),
            ))
        if "index" in what:
            for index in indexes:
                result = await SyncIndexKline(container.kline_port, repo).execute(index)
                tasks.append((f"index:{index}", result))
        for name, result in tasks:
            results[name] = result.to_dict()
    return results


async def _run(args: argparse.Namespace) -> int:
    what = [item.strip() for item in args.what.split(",") if item.strip()]
    unknown = [item for item in what if item not in ALL_WHAT and item not in EXTRA_WHAT]
    if unknown:
        print(f"未知 --what: {unknown}", file=sys.stderr)
        return 2
    trade_date = date.fromisoformat(args.date) if args.date else None
    indexes = tuple(args.index) if args.index else DEFAULT_INDEXES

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
