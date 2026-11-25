"""只读回测：贴板排队在不同 `let_ratio` 口径下的成交率与耗时（item 209）。

**只读**：本脚本只发 SELECT，不开写事务、不落任何表；可以安全指向共享库。

做法：从 `quote_book` 里挑最近 N 天「五档贴板」的连续快照段（卖盘空或卖一 ≤ 买一，
即涨停封板形态），把每段当作一次「首轮入队 → 逐快照推进」的模拟，用真实的
`plan_order_fills` 跑 `let_ratio = 0 / 0.5 / 1.0` 三种口径，对比：
能不能成交、在第几个快照成交、耗时多少分钟、成交价。

数据局限（结论要按这个打折）：
- 五档 30 秒一个快照（`SNAPSHOT_INTERVAL_SECONDS`），两轮之间只能靠 `quote_tick.volume`
  差分推断，队列推进精度到快照级，不是逐笔队列。
- 只覆盖 `quote_book` 里存在的票：即挂单/持仓/观察池/强势股 ∪ 手工配置范围（见
  `docs/collection-schedule.md`）；范围外的封板票根本没采到，回测天然缺席。
- 成交价直接取封板价（买一价），没有滑点/盘口深度可言。
- 累计成交量缺失或回退（换日/源重置）时口径是「整段跳过」，与生产一致。

用法：

    cd backend && python -m scripts.backtest_limit_queue                # 最近 2 天
    python -m scripts.backtest_limit_queue --days 3 --limit 30 --qty 100
"""
from __future__ import annotations

import argparse
import asyncio
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from statistics import median

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.shared.kernel.trading_rules import Side
from app.trading.domain.matching import QueueState, plan_order_fills
from app.trading.domain.models import BookLevel, BookView

# 同一段贴板快照允许的最大间隔：采集是 30 秒一轮，留 4 倍容差防止一轮漏采就断段
MAX_SNAPSHOT_GAP = timedelta(seconds=120)
RATIOS = (0.0, 0.5, 1.0)

_BOOK_COLUMNS = """
    code, ts,
    bid1_price, bid1_vol, bid2_price, bid2_vol, bid3_price, bid3_vol,
    bid4_price, bid4_vol, bid5_price, bid5_vol,
    ask1_price, ask1_vol, ask2_price, ask2_vol, ask3_price, ask3_vol,
    ask4_price, ask4_vol, ask5_price, ask5_vol
"""


@dataclass(frozen=True)
class Snapshot:
    ts: datetime
    book: BookView
    seal: int


@dataclass(frozen=True)
class Run:
    code: str
    snapshots: tuple[Snapshot, ...]

    @property
    def limit_up(self) -> Decimal:
        return self.snapshots[0].book.bids[0].price


@dataclass(frozen=True)
class Outcome:
    filled: bool
    snapshots_used: int
    elapsed_minutes: float | None
    price: Decimal | None
    queue_ahead: int | None


def _book(row, *, code: str, ts: datetime) -> BookView | None:
    bids: list[BookLevel] = []
    asks: list[BookLevel] = []
    for i in range(1, 6):
        bid_price, bid_vol = row[f"bid{i}_price"], row[f"bid{i}_vol"]
        if bid_price and bid_vol and bid_vol > 0:
            bids.append(BookLevel(Decimal(str(bid_price)), int(bid_vol)))
        ask_price, ask_vol = row[f"ask{i}_price"], row[f"ask{i}_vol"]
        if ask_price and ask_vol and ask_vol > 0:
            asks.append(BookLevel(Decimal(str(ask_price)), int(ask_vol)))
    if not bids:
        return None
    return BookView(
        code=code,
        bids=tuple(bids),
        asks=tuple(asks),
        ts=ts,
        ingested_at=ts,
        trade_date=ts.date(),
        source="quote_book",
    )


def _volume_at(ticks: list[tuple[datetime, int]], ts: datetime) -> int | None:
    """<= ts 的最近一笔累计成交量；当日无 tick 返回 None（不猜 0）。"""
    index = bisect_right(ticks, (ts, 1 << 62)) - 1
    if index < 0 or ticks[index][0].date() != ts.date():
        return None
    return ticks[index][1]


def simulate(run: Run, ticks: list[tuple[datetime, int]], let_ratio: float, qty: int) -> Outcome:
    limit_up = run.limit_up
    state = QueueState()
    for index, snap in enumerate(run.snapshots):
        out = plan_order_fills(
            side=Side.BUY,
            limit_price=limit_up,
            remaining_qty=qty,
            book=snap.book,
            limit_up=limit_up,
            limit_down=None,
            state=state,
            let_ratio=let_ratio,
            volume_now=_volume_at(ticks, snap.ts),
            now=snap.ts,
        )
        state = out.state
        if out.plan.fills:
            fill = out.plan.fills[0]
            elapsed = (snap.ts - run.snapshots[0].ts).total_seconds() / 60
            return Outcome(True, index + 1, elapsed, fill.price, state.queue_ahead)
    return Outcome(False, len(run.snapshots), None, None, state.queue_ahead)


async def load_runs(engine, *, start: datetime) -> list[Run]:
    sql = text(
        f"""
        SELECT {_BOOK_COLUMNS}
        FROM quote_book
        WHERE ts >= :start
          AND bid1_price IS NOT NULL AND bid1_vol > 0
          AND (ask1_price IS NULL OR ask1_price <= bid1_price)
        ORDER BY code, ts
        """
    )
    async with engine.connect() as conn:
        rows = (await conn.execute(sql, {"start": start})).mappings().all()

    by_code: dict[str, list[Snapshot]] = defaultdict(list)
    for row in rows:
        book = _book(row, code=row["code"], ts=row["ts"])
        if book is None:
            continue
        by_code[row["code"]].append(Snapshot(ts=row["ts"], book=book, seal=book.bids[0].qty))

    runs: list[Run] = []
    for code, snaps in by_code.items():
        current: list[Snapshot] = []
        best: list[Snapshot] = []
        for snap in snaps:
            if current and snap.ts - current[-1].ts > MAX_SNAPSHOT_GAP:
                if len(current) > len(best):
                    best = current
                current = []
            current.append(snap)
        if len(current) > len(best):
            best = current
        if len(best) >= 2:  # 至少「入队 + 一次推进」才有意义
            runs.append(Run(code=code, snapshots=tuple(best)))
    return runs


async def load_ticks(engine, codes: list[str], *, start: datetime) -> dict[str, list[tuple[datetime, int]]]:
    sql = text(
        """
        SELECT code, ts, volume
        FROM quote_tick
        WHERE code = ANY(:codes) AND ts >= :start AND volume IS NOT NULL
        ORDER BY code, ts
        """
    )
    async with engine.connect() as conn:
        rows = (await conn.execute(sql, {"codes": codes, "start": start})).mappings().all()
    ticks: dict[str, list[tuple[datetime, int]]] = defaultdict(list)
    for row in rows:
        ticks[row["code"]].append((row["ts"], int(row["volume"])))
    return ticks


def _fmt(outcome: Outcome) -> str:
    if not outcome.filled:
        queue = "-" if outcome.queue_ahead is None else str(outcome.queue_ahead)
        return f"未成交（{outcome.snapshots_used} 快照，剩 {queue} 股）"
    assert outcome.elapsed_minutes is not None and outcome.price is not None
    return f"@{outcome.price} 第 {outcome.snapshots_used} 快照 / {outcome.elapsed_minutes:.0f} 分钟"


async def main() -> None:
    parser = argparse.ArgumentParser(description="贴板排队 let_ratio 只读回测")
    parser.add_argument("--days", type=int, default=2, help="回看自然日数（默认 2 = 今天/昨天）")
    parser.add_argument("--limit", type=int, default=50, help="最多取多少只票（默认 50）")
    parser.add_argument("--qty", type=int, default=100, help="模拟委托股数（默认 100）")
    args = parser.parse_args()

    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    start = datetime.now().astimezone() - timedelta(days=args.days)
    try:
        runs = await load_runs(engine, start=start)
        runs.sort(key=lambda run: len(run.snapshots), reverse=True)
        runs = runs[: args.limit]
        if not runs:
            print("没有找到贴板快照（或数据不在采集范围内）。")
            return
        ticks = await load_ticks(engine, [run.code for run in runs], start=start)
    finally:
        await engine.dispose()

    print(f"# 贴板排队回测（最近 {args.days} 天，{len(runs)} 只票，模拟 {args.qty} 股）\n")
    header = "| 代码 | 封板价 | 封单量(首) | 快照数 | " + " | ".join(
        f"let_ratio={ratio}" for ratio in RATIOS
    ) + " |"
    print(header)
    print("|" + "---|" * (4 + len(RATIOS)))

    summary: dict[float, list[Outcome]] = {ratio: [] for ratio in RATIOS}
    for run in runs:
        first = run.snapshots[0]
        cells = []
        for ratio in RATIOS:
            outcome = simulate(run, ticks.get(run.code, []), ratio, args.qty)
            summary[ratio].append(outcome)
            cells.append(_fmt(outcome))
        print(
            f"| {run.code} | {run.limit_up} | {first.seal} | {len(run.snapshots)} | "
            + " | ".join(cells)
            + " |"
        )

    print("\n## 汇总\n")
    print("| let_ratio | 成交票数 / 总数 | 成交率 | 成交中位耗时(分钟) |")
    print("|---|---|---|---|")
    for ratio, outcomes in summary.items():
        filled = [out for out in outcomes if out.filled]
        rate = len(filled) / len(outcomes) if outcomes else 0.0
        med = median(out.elapsed_minutes for out in filled) if filled else None
        med_text = f"{med:.0f}" if med is not None else "-"
        print(f"| {ratio} | {len(filled)} / {len(outcomes)} | {rate:.0%} | {med_text} |")

    print(
        "\n> 数据局限：30 秒快照 + 仅采集范围内的票；累计成交量缺失按「整段跳过」处理。"
        "\n> `let_ratio=0` 只认成交消耗、最保守，成交率应理解为下界；比例越高越乐观（可能重复计算成交）。"
    )


if __name__ == "__main__":
    asyncio.run(main())
