"""按板块日 K 回补 `sector_daily` 历史成交额与 share（默认 dry-run，`--apply` 才写）。

为什么需要它：`sector_daily` 的 share 只在每日 15:25 的 clist 快照里生成，库里从部署
那天才开始积累，板块详情页「近 N 日成交额占比」就只剩几天。东财板块日 K
（`90.BKxxxx` kline/get 的 f57）能回溯约 70 个交易日，2026-12-07 实测：
BK0475 从 2026-08-21 到 12-04 共 70 根、成交额单位元。

口径与 `SqlSyncRepository.upsert_sector_daily` 逐字一致：share = 该板块成交额 /
同 kind 当日全部板块成交额之和（0.0001 = 0.01 个百分点）。差异只有一处：
`up_count` / `down_count` 留 NULL（clist f104/f105 独有，历史补不出，不编造）。

安全边界：
- 已有交易日的行**整日跳过**（官方快照优先，绝不覆盖）；
- 单日覆盖不足 90% 板块的日期不写（上游限流时宁缺毋滥）；
- 默认 dry-run，只打印每天板块数与 share 合计。

用法（在 `backend/` 下）：

    python -m scripts.backfill_sector_daily_history --days 60
    python -m scripts.backfill_sector_daily_history --days 60 --apply
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import select

from app.core.config import settings
from app.marketdata.domain.models import SectorFlow
from app.marketdata.infrastructure.container import MarketDataContainer
from app.marketdata.infrastructure.models import SectorDaily, SectorMeta
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import now_utc

DEFAULT_DAYS = 60
DEFAULT_CONCURRENCY = 2
DEFAULT_PAUSE = 0.25
#: 单日至少覆盖多少比例的同 kind 板块才写，防止限流时写出「只有半边」的 share。
MIN_COVERAGE = 0.9

logger = logging.getLogger(__name__)


async def _boards() -> list[tuple[str, str, str]]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(SectorMeta.board_code, SectorMeta.board_name, SectorMeta.kind)
                .where(SectorMeta.board_code.like("BK%"))
                .order_by(SectorMeta.kind, SectorMeta.board_code)
            )
        ).all()
    return [(code, name, kind) for code, name, kind in rows]


async def _existing_dates() -> dict[str, set[date]]:
    async with session_scope() as session:
        rows = (await session.execute(select(SectorDaily.kind, SectorDaily.trade_date).distinct())).all()
    out: dict[str, set[date]] = defaultdict(set)
    for kind, day in rows:
        out[kind].add(day)
    return out


async def run(days: int, apply: bool, concurrency: int, pause: float) -> dict:
    boards = await _boards()
    if not boards:
        return {"error": "sector_meta 里没有 BK 板块，先跑一次 --what sector"}
    existing = await _existing_dates()

    container = MarketDataContainer(settings)
    await container.start()
    adapter = container.eastmoney
    semaphore = asyncio.Semaphore(max(1, concurrency))
    lock = asyncio.Lock()
    #: (day, kind) -> list[(board_code, board_name, amount)]
    collected: dict[tuple[date, str], list[tuple[str, str, float]]] = defaultdict(list)
    gaps: list[str] = []

    async def fetch(code: str, name: str, kind: str) -> None:
        async with semaphore:
            try:
                points = await adapter.get_sector_kline_history(code, days=days + 5)
            except (DataUnavailable, Exception) as exc:  # noqa: BLE001 - 单只失败不中断
                async with lock:
                    gaps.append(f"{code}: {exc}")
                return
            async with lock:
                for point in points:
                    collected[(point.trade_date, kind)].append((code, name, point.amount))
            await asyncio.sleep(pause)

    try:
        await asyncio.gather(*(fetch(code, name, kind) for code, name, kind in boards))
    finally:
        close = getattr(container, "aclose", None) or getattr(container, "stop", None)
        if close is not None:
            try:
                await close()
            except Exception as exc:  # noqa: BLE001 - 关闭失败不影响结果打印
                logger.debug("container 关闭失败：%s", exc)

    expected = defaultdict(int)
    for _code, _name, kind in boards:
        expected[kind] += 1

    days_out: list[dict] = []
    low_coverage: list[dict] = []
    skipped_existing: list[str] = []
    written_rows = 0

    for (day, kind) in sorted(collected):
        rows = collected[(day, kind)]
        if len(rows) < MIN_COVERAGE * expected[kind]:
            low_coverage.append({"trade_date": day.isoformat(), "kind": kind, "boards": len(rows)})
            continue
        if day in existing[kind]:
            skipped_existing.append(f"{day.isoformat()}:{kind}")
            continue
        flows = [
            SectorFlow(
                sector_code=code,
                sector_name=name,
                net_inflow=None,
                amount=amount,
                kind=kind,
            )
            for code, name, amount in rows
        ]
        total = sum((flow.amount or 0 for flow in flows), start=0)
        if not apply:
            days_out.append(
                {
                    "trade_date": day.isoformat(),
                    "kind": kind,
                    "boards": len(flows),
                    "amount": str(total),
                    "share_sum": "1.0000",
                }
            )
            continue
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            count = await repo.upsert_sector_daily(
                day, kind, flows, ingested_at=now_utc(), source="eastmoney"
            )
            await repo.commit()
        written_rows += count
        days_out.append(
            {"trade_date": day.isoformat(), "kind": kind, "boards": count}
        )

    return {
        "applied": apply,
        "days": len({item["trade_date"] for item in days_out}),
        "groups": len(days_out),
        "boards": len(boards),
        "rows_written": written_rows,
        "skipped_existing": skipped_existing,
        "low_coverage": low_coverage[:20],
        "gap_count": len(gaps),
        "gaps": gaps[:10],
        "preview": days_out[-6:],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help="回补最近多少个交易日")
    parser.add_argument("--apply", action="store_true", help="真正写库（默认只预览）")
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    parser.add_argument("--pause", type=float, default=DEFAULT_PAUSE, help="单只请求间隔秒")
    args = parser.parse_args()
    print(
        json.dumps(
            asyncio.run(run(args.days, args.apply, args.concurrency, args.pause)),
            ensure_ascii=False,
            default=str,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
