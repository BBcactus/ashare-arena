"""板块资金：全市场个股资金流覆盖核对 + 本地/上游影子对拍（**只读，不写库**）。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.sector_flow_audit                 # 默认核对最近 10 个交易日
    .venv/Scripts/python.exe -m scripts.sector_flow_audit --date 2026-11-19
    .venv/Scripts/python.exe -m scripts.sector_flow_audit --live-round     # 现网跑一拍盘中快照（会请求东财）

为什么要这个脚本：11-20..11-23 的 `stock_flow` 只采了三池+持仓（199 行/天，不是全市场），
上游 `ulist` 的 `f62` 是当日累计值、收盘后不再可回补——这几天**补不回来**，也不该伪造。
所以这里只做一件事：把「某天 kline_daily 有多少只 / stock_flow 覆盖多少只 / 本地聚合与上游
差多少」摆出来，缺口自己说话。`--live-round` 顺手量一拍真实耗时与请求数（不是压测，是采样）。

退出码：0 = 覆盖与对拍都在阈值内；1 = 有缺口或对拍不干净（给人看，不参与 CI 判定）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections.abc import Sequence
from datetime import date
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.core.config import settings
from app.marketdata.application.sector_flow_local import (
    KINDS,
    compare_sector_flows,
    summarize_recon,
)
from app.marketdata.infrastructure.container import MarketDataContainer
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope

#: 覆盖率的及格线：退市/停牌会造成少量缺失，99% 以上算采全了。
COVERAGE_FLOOR = 0.99


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="板块资金本地口径审计（只读）")
    parser.add_argument("--date", default=None, help="对拍/核对的交易日 YYYY-MM-DD")
    parser.add_argument("--days", type=int, default=10, help="回看多少个交易日（默认 10）")
    parser.add_argument(
        "--live-round",
        action="store_true",
        help="现网跑一拍盘中快照，打印耗时与请求规模（会请求东财）",
    )
    return parser.parse_args(argv)


async def _coverage(repo: SqlSyncRepository, days: int) -> list[dict]:
    """最近 N 个交易日：kline_daily 只数 vs stock_flow 只数。"""
    rows = await repo.stock_flow_coverage(days=days)
    out: list[dict] = []
    for row in rows:
        kline_codes = int(row["kline_codes"])
        flow_codes = int(row["flow_codes"])
        out.append(
            {
                "trade_date": row["trade_date"].isoformat(),
                "kline_codes": kline_codes,
                "flow_codes": flow_codes,
                "coverage": round(flow_codes / kline_codes, 4) if kline_codes else None,
            }
        )
    return out


async def _recon(container: MarketDataContainer, trade_date: date) -> dict:
    """本地收盘值 vs 上游 `sector_flow_daily`（与 15:45 对拍同口径，但**不落库**）。"""
    adapter = container.sector_live
    reference = await adapter.load_reference(trade_date)
    local = await adapter.local_close_flows(trade_date)
    upstream = await adapter.upstream_flows(trade_date)
    if not upstream:
        return {"trade_date": trade_date.isoformat(), "skipped": "上游 sector_flow_daily 没有数据"}
    diffs = compare_sector_flows(
        local=local,
        upstream=upstream,
        board_names=reference.board_names,
        board_kinds=reference.board_kinds,
        members=reference.members,
        universe=reference.codes,
    )
    payload: dict = {"trade_date": trade_date.isoformat(), "local_boards": len(local)}
    for kind in KINDS:
        payload[kind] = summarize_recon(trade_date=trade_date, kind=kind, diffs=diffs).to_payload()
    return payload


async def _live_round(container: MarketDataContainer) -> dict:
    """真跑一拍：现网请求数 + 耗时（判断「5 分钟一拍」是否装得下）。"""
    adapter = container.sector_live
    poller = container.poll_sector_flow
    started = time.perf_counter()
    result = await poller.execute(force=True)
    total = time.perf_counter() - started
    payload = result.to_payload()
    payload["wall_seconds"] = round(total, 3)
    payload["interval_seconds"] = poller.interval_seconds
    payload["load_ratio"] = round(total / poller.interval_seconds, 4)
    payload["adapter"] = type(adapter).__name__
    return payload


async def _run(args: argparse.Namespace) -> int:
    container = MarketDataContainer(settings)
    await container.start()
    exit_code = 0
    try:
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            coverage = await _coverage(repo, max(args.days, 1))
        print("== 个股资金流覆盖（stock_flow / kline_daily）")
        for row in coverage:
            flag = ""
            if row["coverage"] is not None and row["coverage"] < COVERAGE_FLOOR:
                flag = "  <-- 只覆盖三池+持仓，收盘后补不回来（f62 当日累计，隔日归零）"
                exit_code = 1
            print(
                f"  {row['trade_date']}  flow={row['flow_codes']:>5}"
                f"  kline={row['kline_codes']:>5}  coverage={row['coverage']}{flag}"
            )

        target = date.fromisoformat(args.date) if args.date else None
        if target is None:
            async with session_scope() as session:
                repo = SqlSyncRepository(session)
                latest = await repo.latest_stock_flow_date()
            target = latest
        if target is not None:
            print(f"\n== 影子对拍（只读）：{target}")
            recon = await _recon(container, target)
            print(json.dumps(recon, ensure_ascii=False, indent=2))
            clean = [
                recon[kind].get("clean_ratio")
                for kind in KINDS
                if isinstance(recon.get(kind), dict)
            ]
            if any(value is not None and value < 0.99 for value in clean):
                exit_code = 1

        if args.live_round:
            print("\n== 现网跑一拍盘中快照（会请求东财）")
            live = await _live_round(container)
            print(json.dumps(live, ensure_ascii=False, indent=2))
    finally:
        await container.stop()
    return exit_code


def main(argv: Sequence[str] | None = None) -> int:
    logging_setup()
    return asyncio.run(_run(_parse_args(list(argv) if argv else None)))


def logging_setup() -> None:
    import logging

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")


if __name__ == "__main__":
    raise SystemExit(main())
