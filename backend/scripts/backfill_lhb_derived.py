"""从 raw 表重算龙虎榜派生统计（`lhb_stock_stat` / `lhb_market_stat` / `lhb_org`）。

背景（P11）：`org_stats` 卖出桶旧实现累加了错误的列——sell 侧也取 `seat.buy`。卖出席位
装进桶里的是它买列的金额：买列为 0 时表现为 `sell_amt=0`（开发库 67 个 sell-only 桶中
33 个如此），买列非 0 时是错误非零值（其余 34 个，最大 ¥200,425,363.11）。口径修复只影响
**以后**的同步，库里已落的派生行要重算——本脚本按交易日从 `lhb_record` + `lhb_seat` 重建
明细（与 agent 工具面同一条读库链路 `DbSnapshotAdapter.get_lhb_detail`，键与口径不另起炉
灶），过 `derive_lhb` 后走 `replace_lhb_derived` 整日重写该日三张派生表。
**只重算派生层，绝不写 `lhb_record` / `lhb_seat`。**

等价范围（复核后收窄的表述）：
- 重算与采集链路是**数值等价**，不是逐字段字面等价：金额从 `numeric(18,2)` 读回标度归一
  为 2 位小数，`lhb_market_stat.top_net[].net_buy` 这类以 `str()` 写进 jsonb 的金额字面量
  可能由 `x.0` 变 `x.00`（开发库实测 3 个交易日共 8 处，数值相等）。依赖响应文本做相等
  比对的对照/快照测试必须按数值比较。
- `--apply` 会把该日三张派生表所有行的 `ingested_at` 刷新为重算时刻——派生值确实产出于
  此刻，属预期行为；raw 行不动，采集时点的审计线索仍在 `lhb_record`/`lhb_seat`。

写库事务按日独立：`--apply` 时每天一个 `market_repo_scope`，该日三表重写成功即提交；
中途失败已提交的日保留。整脚本幂等（同日重建派生同键同值），中断后重跑安全；dry-run
逐日打印「将写行数 vs 库内既有行数」的计数差，幂等（差 0）可直接观察。

跳过规则（宁可不动，不静默清日）：
- 重建抛 `DataUnavailable`（库里没有该日 raw）→ 跳过并打印原因；
- 该日 `lhb_record` 有行但重建明细的席位总数为 0（`lhb_seat` 无行/席位采集不完整）→
  跳过并记 warning：这种日若放行，整日替换会把既有 `lhb_org` 删空且不补、金额列抹成 NULL，
  与 `SyncLhb` 的 `no_target_rows`/`seats_empty` 可见性同判据（P11 复审 P2-1）；
- 重建出明细但没有任何 `is_primary` 记录（派生三元组全空）→ 跳过：这种日和
  `SyncLhb` 的 `no_target_rows` 守卫同理，整日替换会把既有派生行删空且不补。
一个窗口跑完若没有任何一天被重算（全部跳过或失败），退出码非 0——成功退出必须意味着
确实重算了东西。失败判据更严：**任何一天失败即非 0**（见 `compute_exit_code`），不是
「全部失败才算失败」——部分成功 + 部分失败同样红，末尾按日期点名失败日。

已知口径差：
- 同 code ≥2 条 primary 的异常日，`_primary_details` 按批内顺序「留第一条」，重建批次的
  顺序（`lhb_record` 无稳定排序）可能与原始采集批不同，留哪条不保证与当时一致；每票恰好
  一条 primary 的日期（正常链路）无此问题。异常日由 `primary_count_anomalies` 逐日打印
  点名，不拦截。
- 席位缺失守卫是**整日粒度**：只在「该日 `lhb_record` 有行、重建明细的席位总数为 0」时
  跳过整日，不做逐票/逐桶判断。primary 明细自身无席位、但同批其它明细有席位的日期会照常
  放行，该票既有的 `lhb_org` 行（桶键 `(归一 code, 席位名)`）会随整日替换被删掉且不补——
  与 `SyncLhb` 的 `seats_empty` 可见性同为整日（本批）口径。

用法（在 `backend/` 下）：
    python -m scripts.backfill_lhb_derived                              # dry run：只算不写
    python -m scripts.backfill_lhb_derived --since 2026-11-30 --until 2026-12-04
    python -m scripts.backfill_lhb_derived --apply                      # 写库
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import func, select

from app.marketdata.application.lhb_stats import (
    derive_lhb,
    primary_count_anomalies,
)
from app.marketdata.domain.models import LhbDetail
from app.marketdata.infrastructure.container import market_repo_scope
from app.marketdata.infrastructure.db_snapshot import DbSnapshotAdapter
from app.marketdata.infrastructure.models import (
    LhbMarketStat,
    LhbOrg,
    LhbRecord,
    LhbStockStat,
)
from app.shared.infra.db import dispose_engine, session_scope
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import now_utc

logger = logging.getLogger(__name__)

DetailsFor = Callable[[date], Awaitable[list[LhbDetail]]]
RepoScope = Callable[[], AbstractAsyncContextManager[Any]]


def _parse_day(text: str) -> date:
    return datetime.strptime(text, "%Y-%m-%d").date()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="重算龙虎榜派生统计（只动派生三表）")
    parser.add_argument("--since", default=None, help="起点交易日 YYYY-MM-DD（含）")
    parser.add_argument("--until", default=None, help="终点交易日 YYYY-MM-DD（含）")
    parser.add_argument(
        "--apply", action="store_true", help="真正写库；不加时只算不写（默认 dry run）"
    )
    return parser.parse_args(argv)


def filter_days(
    days: list[date], *, since: date | None = None, until: date | None = None
) -> list[date]:
    """闭区间 `[since, until]` 过滤并按日期升序（与 `--since/--until` 同口径）。"""
    kept = [
        day
        for day in days
        if (since is None or day >= since) and (until is None or day <= until)
    ]
    return sorted(kept)


@dataclass
class DayOutcome:
    """单日重算结果：`skipped` 非空表示未派生未写库；`written` 只在 `--apply` 生效时为真。"""

    day: date
    skipped: str | None = None
    stock: int = 0
    market: bool = False
    org: int = 0
    records: int = 0
    seats: int = 0
    written: bool = False
    anomalies: dict[str, int] = field(default_factory=dict)


def diff_note(new: int, old: int) -> str:
    """「库内既有 N，差 ±M」：dry-run 里就是「若写库会改动多少」的计数差。"""
    delta = new - old
    return f"（库内 {old}，{'+' if delta >= 0 else ''}{delta}）"


def compute_exit_code(*, recomputed: int, total_days: int, failed: int) -> int:
    """退出码判据：有失败日，或候选日全被跳过（没有任何一天真正重算）→ 非 0。

    成功退出必须意味着确实重算了东西；「全跳过 + 退出 0」会让席位缺失这类
    数据不完整被当成一次正常完成（P11 复审 P2-1）。窗口内没有候选日是空操作，
    仍算成功。
    """
    if failed:
        return 1
    if total_days and not recomputed:
        return 1
    return 0


async def recompute_day(
    day: date,
    *,
    details_for: DetailsFor,
    open_repo: RepoScope,
    apply: bool,
    ingested_at: datetime,
) -> DayOutcome:
    """重建该日明细 → `derive_lhb` → （`apply` 时）`replace_lhb_derived` 整日重写。

    dry-run 走完重建与派生（行数以真实派生结果为准），只跳过写库这一步；任何情况下
    不触碰 `lhb_record` / `lhb_seat`。派生计算全部在开写库 scope 之前完成——守卫
    （不可还原 / 席位缺失 / 零 primary）命中时不可能已经动了派生表。
    """
    try:
        details = await details_for(day)
    except DataUnavailable as exc:
        return DayOutcome(day, skipped=f"不可还原：{exc}")
    if not details:
        return DayOutcome(day, skipped="库里该日没有 lhb_record 行，无明细可派生")
    seat_total = sum(len(detail.seats_buy) + len(detail.seats_sell) for detail in details)
    if seat_total == 0:
        # record 有行而 seat 无行（或全空席位）＝该日席位采集不完整：放行会把
        # 既有 lhb_org 整日删空、stock/market 金额列抹成 NULL，与 no_target_rows 同禁。
        reason = (
            f"席位缺失，采集可能不完整（record {len(details)} 条、seat 0 条），"
            "跳过、不动该日既有派生行"
        )
        logger.warning("lhb 重算跳过 %s：%s", day, reason)
        return DayOutcome(day, skipped=reason, records=len(details), seats=0)
    stats, market, orgs = derive_lhb(details, day)
    if not stats and market is None and not orgs:
        return DayOutcome(
            day,
            skipped="该日没有任何 is_primary 记录，跳过（避免整日删空派生行）",
            records=len(details),
            seats=seat_total,
        )
    anomalies = primary_count_anomalies(details)
    outcome = DayOutcome(
        day,
        stock=len(stats),
        market=market is not None,
        org=len(orgs),
        records=len(details),
        seats=seat_total,
        anomalies=anomalies,
    )
    if apply:
        async with open_repo() as repo:
            await repo.replace_lhb_derived(
                day,
                stock_stats=stats,
                market_stat=market,
                orgs=orgs,
                ingested_at=ingested_at,
            )
            await repo.commit()
        outcome.written = True
    return outcome


async def _fetch_days() -> list[date]:
    """`lhb_record` 里出现过的全部交易日（候选日；`filter_days` 再按窗口筛）。

    只从 raw 侧枚举：派生表存在而 raw 已无记录的孤日（手工删过 raw 等）不动，
    重算不会把它们清掉。
    """
    async with session_scope() as session:
        rows = (
            await session.execute(select(LhbRecord.trade_date).distinct())
        ).scalars().all()
    return list(rows)


async def _run(*, apply: bool, since: date | None, until: date | None) -> int:
    try:
        return await _backfill(apply=apply, since=since, until=until)
    finally:
        # 与查询在同一个事件循环里释放连接池，避免 asyncpg "Event loop is closed" 噪声
        await dispose_engine()


async def _existing_counts(days: list[date]) -> dict[date, dict[str, int]]:
    """库内三张派生表按日行数（只读）：dry-run 用它给「将写 vs 现有」的计数差。"""
    out: dict[date, dict[str, int]] = {day: {"stock": 0, "org": 0, "market": 0} for day in days}
    for model, key in (
        (LhbStockStat, "stock"),
        (LhbOrg, "org"),
        (LhbMarketStat, "market"),
    ):
        async with session_scope() as session:
            rows = (
                await session.execute(
                    select(model.trade_date, func.count()).group_by(model.trade_date)
                )
            ).all()
        for day, count in rows:
            if day in out:
                out[day][key] = int(count)
    return out


async def _backfill(*, apply: bool, since: date | None, until: date | None) -> int:
    days = filter_days(await _fetch_days(), since=since, until=until)
    if not days:
        print("lhb_record 在窗口内没有可重算的交易日，无事可做")
        return 0
    counts = await _existing_counts(days)

    print(
        f"{'重算写库' if apply else 'dry run'}：{days[0]} ~ {days[-1]} 共 {len(days)} 个交易日"
        "（重建走 DbSnapshotAdapter.get_lhb_detail，派生走 derive_lhb，"
        "只重写 lhb_stock_stat/lhb_market_stat/lhb_org）"
    )
    adapter = DbSnapshotAdapter(session_scope)
    ingested_at = now_utc()
    failed: list[str] = []
    skipped: list[tuple[date, str]] = []
    recomputed = 0
    totals = {"stock": 0, "org": 0, "market": 0}
    for day in days:
        try:
            outcome = await recompute_day(
                day,
                details_for=adapter.get_lhb_detail,
                open_repo=market_repo_scope,
                apply=apply,
                ingested_at=ingested_at,
            )
        except Exception as exc:  # noqa: BLE001 - 单日失败不停整批：打印后继续，退出码点名
            failed.append(f"{day}：{exc!r}")
            print(f"  {day}  失败: {exc!r}")
            continue
        if outcome.skipped:
            skipped.append((day, outcome.skipped))
            print(f"  {day}  跳过: {outcome.skipped}")
            continue
        recomputed += 1
        totals["stock"] += outcome.stock
        totals["org"] += outcome.org
        totals["market"] += 1 if outcome.market else 0
        anomaly_note = (
            f"，primary 异常 {len(outcome.anomalies)} 票: "
            + "、".join(f"{code}×{n}" for code, n in outcome.anomalies.items())
            if outcome.anomalies
            else ""
        )
        old = counts.get(day, {"stock": 0, "org": 0, "market": 0})
        suffix = "已整日重写" if outcome.written else "未写库"
        print(
            f"  {day}  record {outcome.records}/seat {outcome.seats} → "
            f"个股 {outcome.stock} {diff_note(outcome.stock, old['stock'])}，"
            f"营业部 {outcome.org} {diff_note(outcome.org, old['org'])}，"
            f"市场 {'有' if outcome.market else '无'} "
            f"{diff_note(1 if outcome.market else 0, old['market'])}，{suffix}{anomaly_note}"
        )

    print(
        f"完成：{recomputed}/{len(days)} 个交易日，"
        f"个股统计 {totals['stock']} 行、营业部统计 {totals['org']} 行、"
        f"市场统计 {totals['market']} 日"
        + ("" if apply else "（dry run，未写库）")
    )
    if skipped:
        print(f"跳过 {len(skipped)} 日：{'; '.join(f'{d}（{r}）' for d, r in skipped)}")
    if failed:
        print(f"失败 {len(failed)} 日：{'; '.join(failed)}")
    exit_code = compute_exit_code(recomputed=recomputed, total_days=len(days), failed=len(failed))
    if exit_code and not failed:
        print(f"没有任何交易日被重算（{len(skipped)} 个候选日全部跳过）：先核对窗口内 raw 完整性")
    elif not apply:
        print("dry run: nothing written; re-run with --apply to write")
    return exit_code


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    since = _parse_day(args.since) if args.since else None
    until = _parse_day(args.until) if args.until else None
    if since and until and since > until:
        print("--since 不能晚于 --until")
        return 2
    return asyncio.run(_run(apply=args.apply, since=since, until=until))


if __name__ == "__main__":
    raise SystemExit(main())
