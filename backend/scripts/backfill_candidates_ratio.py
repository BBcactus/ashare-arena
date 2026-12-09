"""把 `candidates` 的存量百分数重算成 ratio（审计 B3/B4/C2 的数据回填）。

背景：`candidates.seal_pct` / `candidates.turnover` 长期存百分数（5.00 = 5%），
与 `zt_pool.seal_ratio` / `zt_pool.turnover_pct` 的 ratio（0.05 = 5%）同名不同义，
前端按 ratio 渲染会差 100 倍。迁移 `20261211_candidates_ratio` 已就地 ÷100，
本脚本提供**等价的按交易日重算**：`candidates` 是派生表（每日覆盖写），
从 `zt_pool` / `stock_flow` / `emotion_daily` 重新打分是唯一权威口径，
可与迁移后的值逐行对拍。

**概念维口径警示（2026-12-09）**：不传 `--concept-as-of` 时重算用**当前**
`sector_member` 成分——对历史日会把概念维按最新名单静默改写（与 20:30 补扫
「按交易日 15:35 计划首评时点的 as-of 快照重算」不是同一口径）。需要保持原概念维
的历史日请传 `--concept-as-of <snapshot_date>`（`sector_member_snapshot_batch`
的快照日，脚本会先校验该日快照完整再写库）；**逐目标日时序校验**：所选快照的
`as_of` 必须不晚于每个目标日的 15:35 计划首评时点（`LHB_BACKFILL_ANCHOR_TIME`），
任一日不满足（快照对该日是未来数据、首评时观测不到）即列出不合格日期并退出 1——
拆分日期区间或换更早的完整快照；`system.data_repair` 的 candidates 重算同样是
当前成分口径且无对应参数。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.backfill_candidates_ratio           # 只读盘点
    .venv/Scripts/python.exe -m scripts.backfill_candidates_ratio --apply   # 重算写库
    .venv/Scripts/python.exe -m scripts.backfill_candidates_ratio --apply --from 2026-11-09 --to 2026-11-23
    .venv/Scripts/python.exe -m scripts.backfill_candidates_ratio --apply \
        --from 2026-12-08 --to 2026-12-08 --concept-as-of 2026-12-07       # 按指定快照重算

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

from sqlalchemy import func, select

from app.analysis.application.scoring import LHB_BACKFILL_ANCHOR_TIME, RefreshCandidates
from app.analysis.infrastructure.models import CandidateRow
from app.analysis.infrastructure.repository import SqlCandidateRepository, SqlCandidateSource
from app.marketdata.infrastructure.models import SectorMemberSnapshotBatch
from app.shared.infra.db import dispose_engine, session_scope
from app.shared.kernel.time import combine_cn, to_beijing_iso

# 迁移当天之前的存量行都是百分数；重算不看这个边界（重算总是对的），只用于盘点展示
LEGACY_PCT_BEFORE = date(2026, 12, 11)


def _parse_day(text: str) -> date:
    return datetime.strptime(text, "%Y-%m-%d").date()


async def _run(
    *, apply: bool, start: date | None, end: date | None, concept_as_of: date | None
) -> int:
    try:
        return await _backfill(
            apply=apply, start=start, end=end, concept_as_of=concept_as_of
        )
    finally:
        # 与查询在同一个事件循环里释放连接池，避免 asyncpg "Event loop is closed" 噪声
        await dispose_engine()


async def _snapshot_complete(session, snapshot_date: date) -> bool:
    """该快照日的 concept batch 是否完整（口径同 analysis 补扫的完整性判据）。

    完整性 = `sector_member_snapshot_batch` 里该日 kind=concept 的行数 > 0、各行
    `expected_boards` 一致且行数 = 该值。不完整快照（上游分批刷新中途）不能用于重算，
    否则概念维会按半份名单计算。
    """
    expected = func.max(SectorMemberSnapshotBatch.expected_boards)
    row = (
        await session.execute(
            select(
                func.count(),
                func.min(SectorMemberSnapshotBatch.expected_boards),
                expected,
            ).where(
                SectorMemberSnapshotBatch.snapshot_date == snapshot_date,
                SectorMemberSnapshotBatch.kind == "concept",
            )
        )
    ).one()
    count, low, high = row
    return bool(count) and low == high and count == high and (high or 0) > 0


async def _snapshot_as_of(session, snapshot_date: date) -> datetime | None:
    """该快照日的观测时点（batch 行同一事务写入，as_of 一致；取 max 即代表值）。

    时序校验的基准：重算目标日时，所选快照必须是该日 15:35 计划首评时点**之前**
    已观测到的（`as_of <= combine_cn(day, LHB_BACKFILL_ANCHOR_TIME)`），否则快照对
    该日是未来数据，概念维会混入首评时看不到的成分。
    """
    return await session.scalar(
        select(func.max(SectorMemberSnapshotBatch.as_of)).where(
            SectorMemberSnapshotBatch.snapshot_date == snapshot_date,
            SectorMemberSnapshotBatch.kind == "concept",
        )
    )


async def _backfill(
    *, apply: bool, start: date | None, end: date | None, concept_as_of: date | None
) -> int:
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

        if concept_as_of is not None:
            if not await _snapshot_complete(session, concept_as_of):
                print(
                    f"ERROR: 快照日 {concept_as_of} 没有完整的概念成分快照"
                    "（sector_member_snapshot_batch 当日 kind=concept 行缺失/不齐），拒绝重算"
                )
                return 1
            snapshot_as_of = await _snapshot_as_of(session, concept_as_of)
            if snapshot_as_of is None:  # 完整性校验已保证行存在；防御空集合
                print(f"ERROR: 快照日 {concept_as_of} 的 as_of 缺失，拒绝重算")
                return 1
            too_late = [
                day
                for day in days
                if snapshot_as_of > combine_cn(day, LHB_BACKFILL_ANCHOR_TIME)
            ]
            if too_late:
                print(
                    f"ERROR: 快照日 {concept_as_of}（as_of={to_beijing_iso(snapshot_as_of)}）"
                    "晚于以下目标交易日的 15:35 计划首评时点，对该日是未来数据、"
                    "首评时观测不到，拒绝重算："
                )
                for day in too_late:
                    print(f"  {day}")
                print(
                    "处理：把 --from/--to 拆成只含快照 as_of 之后的交易日，"
                    "或改用更早的完整快照。"
                )
                return 1
            print(f"  概念维：按 as-of 快照 {concept_as_of} 重算（保持原概念维）")
        else:
            print(
                "  WARNING: 未指定 --concept-as-of：重算使用**当前** sector_member 成分，"
                "历史日的概念维会被静默改写；需要保持原概念维时传快照日"
                "（如 --concept-as-of 2026-12-07）。"
            )

        if not apply:
            print("dry run: nothing written; re-run with --apply to re-derive")
            return 0

        refresh = RefreshCandidates(SqlCandidateSource(session), SqlCandidateRepository(session))
        failed: list[date] = []
        for day in days:
            result = await refresh.execute(day, concept_as_of=concept_as_of)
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
    parser.add_argument(
        "--concept-as-of",
        dest="concept_as_of",
        type=_parse_day,
        help=(
            "概念成分快照日 YYYY-MM-DD（sector_member_snapshot_batch.snapshot_date）："
            "重算历史日时按该快照的概念成分，保持原概念维；脚本会校验该快照完整、"
            "且 as_of 不晚于每个目标日的 15:35 计划首评时点（未来快照拒绝重算）。"
            "不传=当前 sector_member 成分（会改写历史日概念维，仅适合重建派生值）"
        ),
    )
    args = parser.parse_args(argv)
    return asyncio.run(
        _run(
            apply=args.apply,
            start=args.start,
            end=args.end,
            concept_as_of=args.concept_as_of,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
