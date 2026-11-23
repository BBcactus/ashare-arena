"""一次性把 `emotion_daily.premium_avg` 的历史百分数归一成 ratio。

背景（`docs/data-audit-2026-11-23.md` M4）：旧情绪引擎把「昨日涨停股今日平均涨幅」按
**百分数**落库（-3.4 = -3.4%），2026-11-23 起新引擎按**比例**落库（0.0769 = +7.69%）。
读接口按项目约定「存 ratio、前端乘 100」序列化，于是历史页把 -3.4 显示成 -340.00%。

本脚本只动 `emotion_daily.premium_avg` 一列，**不碰** `stock_flow` / `pool_flow` /
`lhb` 等其它 pct 列（它们的存显一致，没有用户可见错误，另案处理）。

判定规则（与 `app/marketdata/domain/sentiment.py:normalize_premium_ratio` 同一口径的量级版）：
- 只处理 `trade_date < 2026-11-23` 的行（新引擎从这天起就写 ratio，之前的都是百分数）；
- 且 `abs(premium_avg) > 0.05`：换算后的真实 ratio 最大 0.0491（历史最大 4.91%），
  所以 0.05 是「已经归一过」的地板。这条同时保证**幂等**——跑完再跑一次，待改行数为 0。
  旧引擎写过 |v| ≤ 0.05 的百分数（如 0.04 = 0.04%），换算后与 ratio 无法区分，保留原值并单独列出。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.normalize_pct_columns            # 只读盘点（默认）
    .venv/Scripts/python.exe -m scripts.normalize_pct_columns --apply    # 真改
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import select, update

from app.marketdata.infrastructure.models import EmotionDaily
from app.shared.infra.db import dispose_engine, session_scope

# 新引擎开始写 ratio 的第一个交易日：这一天及以后的行已经是 ratio
RATIO_SINCE = date(2026, 11, 23)
# 幂等地板：历史百分数换算后最大 0.0491，|v| ≤ 0.05 视为「已归一」
ALREADY_NORMALIZED_MAX = Decimal("0.05")
HUNDRED = Decimal(100)


def _pending(rows: list[tuple[date, Decimal | None]]) -> list[tuple[date, Decimal, Decimal]]:
    """挑出待换算的行：(trade_date, 旧值, 新值)，按日期升序。"""
    out: list[tuple[date, Decimal, Decimal]] = []
    for trade_date, value in sorted(rows, key=lambda item: item[0]):
        if value is None or trade_date >= RATIO_SINCE:
            continue
        if abs(value) <= ALREADY_NORMALIZED_MAX:
            continue
        out.append((trade_date, value, value / HUNDRED))
    return out


def _print_rows(rows: list[tuple[date, Decimal, Decimal]], limit: int = 50) -> None:
    for trade_date, old, new in rows[:limit]:
        print(f"  {trade_date}  {old}  ->  {new}")
    if len(rows) > limit:
        print(f"  ... 其余 {len(rows) - limit} 行略")


async def _run(*, apply: bool) -> int:
    try:
        return await _normalize(apply=apply)
    finally:
        # 与查询在同一个事件循环里释放连接池，避免 asyncpg "Event loop is closed" 噪声
        await dispose_engine()


async def _normalize(*, apply: bool) -> int:
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(EmotionDaily.trade_date, EmotionDaily.premium_avg).order_by(
                    EmotionDaily.trade_date
                )
            )
        ).all()
        if not rows:
            print("emotion_daily 没有行，无事可做")
            return 0

        pending = _pending([(row[0], row[1]) for row in rows])
        # 旧引擎 ≤ 0.05 的行：换算后与 ratio 同量级，按约定保留，单独列出来让人知道边界在哪
        ambiguous = [
            (trade_date, value)
            for trade_date, value in rows
            if value is not None
            and trade_date < RATIO_SINCE
            and abs(value) <= ALREADY_NORMALIZED_MAX
        ]
        already = [row for row in rows if row[0] >= RATIO_SINCE and row[1] is not None]

        print(f"emotion_daily.premium_avg：共 {len(rows)} 行")
        print(f"  已是 ratio（>= {RATIO_SINCE}）：{len(already)} 行")
        print(f"  待换算（< {RATIO_SINCE} 且 |v| > {ALREADY_NORMALIZED_MAX}）：{len(pending)} 行")
        if pending:
            span = f"{pending[0][0]} ~ {pending[-1][0]}"
            print(f"  区间：{span}")
            _print_rows(pending)
        if ambiguous:
            print(
                f"  视为已归一、保留不动（交界日之前但 |v| <= {ALREADY_NORMALIZED_MAX}，"
                f"与 ratio 同量级）：{len(ambiguous)} 行"
            )
            for trade_date, value in ambiguous[:10]:
                print(f"    {trade_date}  {value}")

        if not pending:
            print("nothing to normalize")
            return 0
        if not apply:
            print("dry run: nothing written; re-run with --apply to normalize")
            return 0

        for trade_date, _old, new in pending:
            await session.execute(
                update(EmotionDaily)
                .where(EmotionDaily.trade_date == trade_date)
                .values(premium_avg=new)
            )
        await session.commit()
        print(f"updated {len(pending)} rows")

        # 复核：用同一套判据重读，必须 0 待改（幂等）
        after_raw = (
            await session.execute(
                select(EmotionDaily.trade_date, EmotionDaily.premium_avg).order_by(
                    EmotionDaily.trade_date
                )
            )
        ).all()
        remaining = _pending([(row[0], row[1]) for row in after_raw])
        print(f"verify: 剩余待改 {len(remaining)} 行")
        if remaining:
            print("ERROR: 归一后仍有待改行（判据或写入有问题）")
            return 1
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    args = parser.parse_args(argv)
    return asyncio.run(_run(apply=args.apply))


if __name__ == "__main__":
    raise SystemExit(main())
