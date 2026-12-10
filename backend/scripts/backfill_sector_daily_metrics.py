"""回填 `sector_daily` 的五列派生值：rank_pct / crowd / share_delta / main_net / zt_count。

背景：这五列历史上从未被写路径填充（全表 0 行非空），读侧一直在现算。
本脚本按交易日从早到晚调用 `SqlSyncRepository.refresh_sector_daily_metrics`，
只 UPDATE 这五列，不动 `amount/share/up_count/down_count/source/ingested_at`。
算法与读侧现算对齐（口径见 `docs/data-model.md` §sector_daily）：

- `rank_pct` = 当日 share 的同 kind 横截面归一化名次（1=最高；缺少快照的
  `sector_meta` 板块计入分母但不写行）；
- `crowd` = share ÷ 前 5 个「`sector_daily` 已有数据」的交易日均值（不含当天，
  不足 5 个给 NULL）；
- `share_delta` = share − **上一交易日**（交易日历）share；上一交易日缺行给 NULL；
- `main_net` = 同日 `sector_flow_daily.main_net`；无资金流行保持 NULL；
- `zt_count` = 当日 `zt_pool` 有数据时，按「当前成分 ∩ 涨停池」计数；没有涨停池
  数据的日期保持 NULL（不当 0）。

幂等：重复跑同一天会算出同一组值并覆盖，不会产生重复行或脏值；只动这五列。

安全边界：只写 `backend/.env` 的 `DATABASE_URL` 指向的库（共享开发库）。
默认 dry-run 只打印基线；`--apply` 才 UPDATE。

用法（在 `backend/` 下）：

    python -m scripts.backfill_sector_daily_metrics
    python -m scripts.backfill_sector_daily_metrics --apply
    python -m scripts.backfill_sector_daily_metrics --from 2026-10-01 --to 2026-12-10 --apply
    python -m scripts.backfill_sector_daily_metrics --kinds industry,concept --apply
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import date
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketdata.infrastructure.models import SectorDaily
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope

DEFAULT_KINDS = ("industry", "concept", "sw1", "sw2")
DERIVED_COLUMNS = ("rank_pct", "crowd", "share_delta", "main_net", "zt_count")
logger = logging.getLogger(__name__)


def _kind_filter(kinds: tuple[str, ...] | None):
    if not kinds:
        return []
    return [SectorDaily.kind.in_(kinds)]


async def _column_stats(
    session: AsyncSession, kinds: tuple[str, ...] | None
) -> dict[str, Any]:
    """总数 + 五列非空计数（可按 kind 过滤）。"""
    filters = _kind_filter(kinds)
    row = (
        await session.execute(
            select(
                func.count().label("total"),
                *(func.count(getattr(SectorDaily, col)).label(col) for col in DERIVED_COLUMNS),
                func.count(SectorDaily.share).label("share"),
            ).where(*filters)
        )
    ).one()
    by_kind = (
        await session.execute(
            select(
                SectorDaily.kind,
                func.count().label("total"),
                *(func.count(getattr(SectorDaily, col)).label(col) for col in DERIVED_COLUMNS),
            )
            .where(*filters)
            .group_by(SectorDaily.kind)
            .order_by(SectorDaily.kind)
        )
    ).all()
    return {
        "total": row.total,
        "share_non_null": row.share,
        **{col: getattr(row, col) for col in DERIVED_COLUMNS},
        "by_kind": [
            {
                "kind": item.kind,
                "total": item.total,
                **{col: getattr(item, col) for col in DERIVED_COLUMNS},
            }
            for item in by_kind
        ],
    }


async def _trade_dates(
    session: AsyncSession,
    *,
    kinds: tuple[str, ...] | None,
    start: date | None,
    end: date | None,
) -> list[date]:
    stmt = select(SectorDaily.trade_date).distinct()
    if kinds:
        stmt = stmt.where(SectorDaily.kind.in_(kinds))
    if start is not None:
        stmt = stmt.where(SectorDaily.trade_date >= start)
    if end is not None:
        stmt = stmt.where(SectorDaily.trade_date <= end)
    return list((await session.execute(stmt.order_by(SectorDaily.trade_date))).scalars())


async def backfill(
    *,
    apply: bool,
    start: date | None = None,
    end: date | None = None,
    kinds: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    async with session_scope() as session:
        baseline = await _column_stats(session, kinds)
        dates = await _trade_dates(session, kinds=kinds, start=start, end=end)
        planned_rows = await session.scalar(
            select(func.count()).where(
                SectorDaily.trade_date.in_(dates),
                *_kind_filter(kinds),
            )
        ) if dates else 0

    written: dict[str, int] = {kind: 0 for kind in (kinds or DEFAULT_KINDS)}
    per_day: list[dict[str, Any]] = []
    if apply:
        for day in dates:
            async with session_scope() as session:
                repo = SqlSyncRepository(session)
                stats = await repo.refresh_sector_daily_metrics(day, kinds=kinds)
                await repo.commit()
            for kind, count in stats.items():
                written[kind] = written.get(kind, 0) + count
            per_day.append({"trade_date": day.isoformat(), **stats})
    else:
        per_day = [{"trade_date": day.isoformat(), "planned": True} for day in dates]

    async with session_scope() as session:
        after = await _column_stats(session, kinds)

    delta = {
        col: after[col] - baseline[col] for col in ("total", "share_non_null", *DERIVED_COLUMNS)
    }
    return {
        "applied": apply,
        "kinds": list(kinds) if kinds else list(DEFAULT_KINDS),
        "date_range": {
            "from": dates[0].isoformat() if dates else None,
            "to": dates[-1].isoformat() if dates else None,
            "days": len(dates),
        },
        "rows_planned": planned_rows,
        "rows_updated": sum(written.values()),
        "updated_by_kind": written,
        "baseline": baseline,
        "after": after,
        "delta": delta,
        "days": per_day[-10:],
    }


def _parse_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def _parse_kinds(value: str | None) -> tuple[str, ...] | None:
    if not value:
        return None
    kinds = tuple(item.strip() for item in value.split(",") if item.strip())
    unknown = set(kinds) - set(DEFAULT_KINDS)
    if unknown:
        raise SystemExit(f"未知 kind：{sorted(unknown)}；可选 {DEFAULT_KINDS}")
    return kinds


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="start", type=_parse_date, default=None, help="起始交易日（含）")
    parser.add_argument("--to", dest="end", type=_parse_date, default=None, help="结束交易日（含）")
    parser.add_argument(
        "--kinds",
        type=_parse_kinds,
        default=None,
        help="逗号分隔的 kind（默认 industry,concept,sw1,sw2）",
    )
    parser.add_argument("--apply", action="store_true", help="真正写库（默认只预览）")
    args = parser.parse_args()
    result = asyncio.run(
        backfill(apply=args.apply, start=args.start, end=args.end, kinds=args.kinds)
    )
    print(json.dumps(result, ensure_ascii=False, default=str, indent=2))


if __name__ == "__main__":
    main()
