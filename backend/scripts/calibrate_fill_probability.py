"""只读校准：贴板成交概率的封单强度分档 vs 历史确定性成交率（item 209）。

**只读**：只发 SELECT，不写库。

做法：复用 `scripts.backtest_limit_queue` 的贴板片段抽取与确定性队列模拟
（`let_ratio=0`、模拟 100 股），把每只票的**入队封单量 / 流通股本**当封单强度
（同价位下单，股数比 ≈ 金额比），按 `fill_probability.SEAL_RATIO_BUCKETS` 分档，
统计每档的样本量与「结构上能排到并成交」的比例。

为什么用它而不是直接拟合概率：

- 我们库里没有逐笔队列，只有 30 秒五档 + 累计成交量，**看不到「同价位谁先成交」**，
  所以只能测「确定性队列在结构上有没有给到成交机会」，测不到「机会来了能不能被抽中」。
- 概率模型的定位是：在确定性队列已经排到队首之后，再按封单强度打折。校准脚本给的是
  **上限参考**（结构可成交率），先验概率应当低于它，且方向必须随封单强度单调下降。
- 样本来自我们自己的采集范围（几百只票、30 秒粒度，且只覆盖挂过单/观察池/强势股），
  样本量会写在输出里。样本不足时不要改档，改档必须带上新的样本量。

用法：

    cd backend && python -m scripts.calibrate_fill_probability
    python -m scripts.calibrate_fill_probability --days 5 --limit 100 --qty 100
"""

from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from datetime import datetime, timedelta
from statistics import median

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.trading.domain.fill_probability import (
    SEAL_RATIO_BUCKETS,
    SEAL_RATIO_DEEP,
    FillFeatures,
    estimate_fill_probability,
)
from scripts.backtest_limit_queue import Run, load_runs, load_ticks, simulate

BUCKET_LABELS = ("≤1%", "1%~3%", "3%~8%", ">8%")


def bucket_of(ratio: float) -> str:
    for label, (upper, _prob) in zip(BUCKET_LABELS, SEAL_RATIO_BUCKETS, strict=False):
        if ratio <= upper:
            return label
    return BUCKET_LABELS[-1]


def prior_of(ratio: float) -> float:
    value = SEAL_RATIO_DEEP
    for upper, prob in SEAL_RATIO_BUCKETS:
        if ratio <= upper:
            value = prob
            break
    return value


async def load_float_shares(engine, codes: list[str]) -> dict[str, int]:
    sql = text(
        """
        SELECT code, float_shares
        FROM securities
        WHERE code = ANY(:codes) AND float_shares IS NOT NULL AND float_shares > 0
        """
    )
    async with engine.connect() as conn:
        rows = (await conn.execute(sql, {"codes": codes})).mappings().all()
    return {row["code"]: int(row["float_shares"]) for row in rows}


def seal_ratio_of(run: Run, float_shares: dict[str, int]) -> float | None:
    shares = float_shares.get(run.code)
    if not shares:
        return None
    return run.snapshots[0].seal / shares


async def main() -> None:
    parser = argparse.ArgumentParser(description="贴板成交概率分档校准（只读）")
    parser.add_argument("--days", type=int, default=2, help="回看自然日数（默认 2）")
    parser.add_argument("--limit", type=int, default=100, help="最多取多少只票（默认 100）")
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
        float_shares = await load_float_shares(engine, [run.code for run in runs])
    finally:
        await engine.dispose()

    buckets: dict[str, list[tuple[float, bool, float | None]]] = defaultdict(list)
    unknown: list[str] = []
    for run in runs:
        ratio = seal_ratio_of(run, float_shares)
        outcome = simulate(run, ticks.get(run.code, []), 0.0, args.qty)
        if ratio is None:
            unknown.append(run.code)
            continue
        buckets[bucket_of(ratio)].append((ratio, outcome.filled, outcome.elapsed_minutes))

    print(
        f"# 贴板成交概率分档校准（最近 {args.days} 天，{len(runs)} 只票，模拟 {args.qty} 股）\n"
    )
    print("| 封单强度档（封单量/流通股本） | 样本(票) | 结构成交率(let_ratio=0) | 成交中位耗时(分钟) | 先验概率 |")
    print("|---|---|---|---|---|")
    for label in BUCKET_LABELS:
        rows = buckets.get(label, [])
        if not rows:
            print(f"| {label} | 0 | - | - | {_prior_text(label)} |")
            continue
        filled = [row for row in rows if row[1]]
        rate = len(filled) / len(rows)
        med = median(row[2] for row in filled if row[2] is not None) if filled else None
        med_text = f"{med:.0f}" if med is not None else "-"
        print(
            f"| {label} | {len(rows)} | {rate:.0%} | {med_text} | {_prior_text(label)} |"
        )
    if unknown:
        print(f"| 未知（无流通股本） | {len(unknown)} | - | - | 不给概率 |")

    samples = [row for rows in buckets.values() for row in rows]
    if samples:
        thin = [row for row in samples if row[0] <= SEAL_RATIO_BUCKETS[0][0]]
        thick = [row for row in samples if row[0] > SEAL_RATIO_BUCKETS[-1][0]]
        if thin and thick:
            thin_rate = sum(1 for row in thin if row[1]) / len(thin)
            thick_rate = sum(1 for row in thick if row[1]) / len(thick)
            direction = "符合" if thin_rate >= thick_rate else "不符合"
            print(
                f"\n> 方向检验：薄封单({len(thin)} 票) 结构成交率 {thin_rate:.0%}，"
                f"超厚封单({len(thick)} 票) {thick_rate:.0%} → {direction}「封单越厚越难成交」。"
            )
    print(
        "\n> 局限：30 秒快照 + 仅采集范围；这里测的是「确定性队列有没有给到成交机会」，"
        "\n> 不是逐笔队列里的真实成交概率。样本量 < 30 时只看方向，不要据此调档。"
    )


def _prior_text(label: str) -> str:
    """先验概率文字：按档位中值代入 `estimate_fill_probability`（不含时长/开板修正）。"""
    index = BUCKET_LABELS.index(label)
    midpoint = (0.0, 0.005, 0.02, 0.05, 0.15)[index + 1] if index < len(SEAL_RATIO_BUCKETS) else 0.15
    value = estimate_fill_probability(FillFeatures(seal_ratio=midpoint))
    return "-" if value is None else f"{value:.2f}"


if __name__ == "__main__":
    asyncio.run(main())
