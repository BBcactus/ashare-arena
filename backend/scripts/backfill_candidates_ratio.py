"""把 `candidates` 的存量百分数重算成 ratio（审计 B3/B4/C2 的数据回填）。

背景：`candidates.seal_pct` / `candidates.turnover` 长期存百分数（5.00 = 5%），
与 `zt_pool.seal_ratio` / `zt_pool.turnover_pct` 的 ratio（0.05 = 5%）同名不同义，
前端按 ratio 渲染会差 100 倍。迁移 `20261211_candidates_ratio` 已就地 ÷100，
本脚本提供**等价的按交易日重算**：`candidates` 是派生表（每日覆盖写），
从 `zt_pool` / `stock_flow` / `emotion_daily` 重新打分是唯一权威口径，
可与迁移后的值逐行对拍。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.backfill_candidates_ratio           # 只读盘点
    .venv/Scripts/python.exe -m scripts.backfill_candidates_ratio --apply   # 重算写库
    .venv/Scripts/python.exe -m scripts.backfill_candidates_ratio --apply --from 2026-11-09 --to 2026-11-23

回滚：重算不改变可逆性——迁移 `downgrade()` 会把值 ×100 还原；
若只需退回旧口径，`alembic downgrade -1` 即可（派生表丢精度可由上游重算）。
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

from sqlalchemy import select

from app.analysis.application.scoring import RefreshCandidates
from app.analysis.infrastructure.models import CandidateRow
from app.analysis.infrastructure.repository import SqlCandidateRepository, SqlCandidateSource
from app.shared.infra.db import dispose_engine, session_scope

# 迁移当天之前的存量行都是百分数；重算不看这个边界（重算总是对的），只用于盘点展示
LEGACY_PCT_BEFORE = date(2026, 12, 11)


def _parse_day(text: str) -> date:
    return datetime.strptime(text, "%Y-%m-%d").date()


async def _run(*, apply: bool, start: date | None, end: date | None) -> int:
    try:
        return await _backfill(apply=apply, start=start, end=end)
    finally:
        # 与查询在同一个事件循环里释放连接池，避免 asyncpg "Event loop is closed" 噪声
        await dispose_engine()


async def _backfill(*, apply: bool, start: date | None, end: date | None) -> int:
    async with session_scope() as session:
        stmt = select(CandidateRow.trade_date).distinct().order_by(CandidateRow.trade_date)
        if start is not None:
            stmt = stmt.where(CandidateRow.trade_date >= start)
        if end is not None:
            stmt = stmt.where(CandidateRow.trade_date <= end)
        days = [row[0] for row in (await session.execute(stmt)).all()]

        if not days:
            print("candidates 没有行，无事可做")
            return 0

        legacy = [day for day in days if day < LEGACY_PCT_BEFORE]
        print(f"candidates：共 {len(days)} 个交易日（{days[0]} ~ {days[-1]}）")
        print(f"  迁移边界（< {LEGACY_PCT_BEFORE}）之前：{len(legacy)} 个交易日")

        if not apply:
            print("dry run: nothing written; re-run with --apply to re-derive")
            return 0

        refresh = RefreshCandidates(SqlCandidateSource(session), SqlCandidateRepository(session))
        failed: list[date] = []
        for day in days:
            result = await refresh.execute(day)
            status = "gap" if result.get("gap") else f"saved {result['saved']}"
            print(f"  {day}  {status}")
            if result.get("gap"):
                failed.append(day)

        if failed:
            print(f"WARNING: {len(failed)} 个交易日上游不完整，未重算：{failed}")

        # 复核：重算后不应再有 |值| > 1 的 ratio（ratio 的物理上限就是 1 = 100%）
        bad = (
            await session.execute(
                select(CandidateRow.trade_date, CandidateRow.code, CandidateRow.seal_pct,
                       CandidateRow.turnover)
                .where((CandidateRow.seal_pct > 1) | (CandidateRow.turnover > 1))
                .order_by(CandidateRow.trade_date, CandidateRow.code)
            )
        ).all()
        print(f"verify: |ratio| > 1 的行 {len(bad)}")
        for row in bad[:20]:
            print(f"  {row[0]}  {row[1]}  seal_pct={row[2]}  turnover={row[3]}")
        return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    parser.add_argument("--from", dest="start", type=_parse_day, help="起始交易日 YYYY-MM-DD")
    parser.add_argument("--to", dest="end", type=_parse_day, help="结束交易日 YYYY-MM-DD")
    args = parser.parse_args(argv)
    return asyncio.run(_run(apply=args.apply, start=args.start, end=args.end))


if __name__ == "__main__":
    raise SystemExit(main())
