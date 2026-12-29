"""回填/重采日频估值（`fact_valuation`，S2）。

**只能在上线后手动跑**：东财 `ulist.np/get` 只提供「当前时点」的 PE/PB/量比/市值，
上游没有历史序列（设计 §4.1「回填：只能从上线日向前攒」）。

两种模式（按 `--date` 自动选择）：

1. `--date` = 今天（或省略）：现场重采一次，写当天 `fact_valuation`。用于 15:18
   调度失败/进程不在后的补跑；同一交易日重跑只补 NULL，幂等。
2. `--date` < 今天：从 `RAW_STORE_DIR/eastmoney/<UTC 日>.jsonl` 回放当天已落盘的
   `ulist.np/get` 估值响应，重建当天行。**没有 raw 快照的日期直接报错**，不拿今天
   的值冒充历史。

用法（在 `backend/` 下）：
    python -m scripts.backfill_valuation                      # 重采今天（dry-run）
    python -m scripts.backfill_valuation --apply              # 重采今天并写库
    python -m scripts.backfill_valuation --date 2026-12-09 --apply
    python -m scripts.backfill_valuation --date 2026-12-08 --from-raw --apply
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date, datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.core.config import settings
from app.marketdata.application.sync_valuation import SyncValuation
from app.marketdata.domain.models import ValuationRow
from app.marketdata.infrastructure.container import MarketDataContainer
from app.marketdata.infrastructure.eastmoney import parse_valuation_row
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import dispose_engine, session_scope
from app.shared.kernel.time import now_cn, now_utc, to_cn, trade_date_of

#: 回放只认带这组字段的 ulist 请求，避免把资金流/行情批次误当估值。
VALUATION_RAW_FIELDS = frozenset({"f9", "f10", "f12", "f20", "f21", "f23"})


def _parse_day(text: str) -> date:
    return datetime.strptime(text, "%Y-%m-%d").date()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="回填/重采 fact_valuation（仅上线后）")
    parser.add_argument(
        "--date",
        default=None,
        help="目标交易日 YYYY-MM-DD；省略=今天。早于今天时从 raw 快照回放",
    )
    parser.add_argument(
        "--from-raw",
        action="store_true",
        help="强制从 raw 快照回放（默认：早于今天才回放）",
    )
    parser.add_argument(
        "--apply", action="store_true", help="真正写库；不加时只统计（默认 dry run）"
    )
    return parser.parse_args(argv)


def _raw_diffs(target: date) -> tuple[list[ValuationRow], int]:
    """从 raw 镜像重建某交易日的估值行（只读，不写库）。"""
    root = Path(settings.raw_store_dir) / "eastmoney"
    if not root.exists():
        return [], 0
    rows: dict[str, ValuationRow] = {}
    records = 0
    for path in sorted(root.glob("*.jsonl")):
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if record.get("endpoint") != "ulist.np/get":
                    continue
                fields = set(
                    str((record.get("request") or {}).get("fields") or "").split(",")
                )
                if not VALUATION_RAW_FIELDS <= fields:
                    continue
                try:
                    captured = datetime.fromisoformat(str(record["ts"]))
                except (KeyError, ValueError):
                    continue
                if to_cn(captured).date() != target:
                    continue
                records += 1
                diff = (((record.get("payload") or {}).get("data") or {}).get("diff")) or []
                if isinstance(diff, dict):
                    diff = list(diff.values())
                for item in diff:
                    row = parse_valuation_row(item, ingested_at=captured)
                    if row is not None and row.has_any_value():
                        rows.setdefault(row.code, row)
    return list(rows.values()), records


async def _universe(repo: SqlSyncRepository, target: date) -> tuple[list[str], str]:
    codes = await repo.kline_codes_on(target)
    if codes:
        return codes, "kline_daily"
    return await repo.active_security_codes(), "securities"


async def _run(args: argparse.Namespace) -> int:
    today = trade_date_of(now_cn())
    target = _parse_day(args.date) if args.date else today
    if target > today:
        print(f"目标日 {target} 在未来，拒绝执行")
        return 2
    replay = args.from_raw or target < today

    container = MarketDataContainer(settings)
    await container.start()
    try:
        if replay:
            rows, records = _raw_diffs(target)
            if not rows:
                print(
                    f"{target} 没有可回放的 ulist 估值 raw 快照"
                    f"（{settings.raw_store_dir}/eastmoney）；上游只有当日值，无法补历史"
                )
                return 3
            async with session_scope() as session:
                repo = SqlSyncRepository(session)
                universe, universe_source = await _universe(repo, target)
                covered = {row.code for row in rows}
                wanted = [code for code in universe if code] if universe else sorted(covered)
                coverage = (
                    sum(1 for code in wanted if code in covered) / len(wanted)
                    if wanted
                    else 1.0
                )
                print(
                    f"{target} raw 回放：records={records} rows={len(rows)} "
                    f"universe={len(wanted)}({universe_source}) coverage={coverage:.1%}"
                )
                if not args.apply:
                    print("dry run：加 --apply 才会写库")
                    return 0
                written = await repo.upsert_valuations(
                    target, rows, ingested_at=now_utc(), source="eastmoney"
                )
                await repo.commit()
                print(f"写入 fact_valuation {written} 行（{target}）")
                return 0

        port = getattr(container, "eastmoney", None)
        if port is not None and not hasattr(port, "get_valuations"):
            port = None
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            if not args.apply:
                universe, universe_source = await _universe(repo, target)
                print(
                    f"{target} 现场重采（dry run）：universe={len(universe)}"
                    f"({universe_source})；加 --apply 才会写库"
                )
                return 0
            result = await SyncValuation(
                port, repo, gap_recorder=container.gap_recorder
            ).execute(trade_date=target, now=now_cn())
            payload = result.to_dict()
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if result.gap is None else 1
    finally:
        await container.stop()
        await dispose_engine()


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_run(_parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
