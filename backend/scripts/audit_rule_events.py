"""校验 `origin='rule'` 的规则事件是否落在非交易日（只读巡检 + 可选的标记回填）。

**背景**：2026-11-22（周日）09:33 盘中巡检（`PulseEngine`）照常跑了，从东财拿到的是
上一交易日（11-20）的涨停池 / 炸板池 / 板块快照，却按 `trade_date_of(as_of)` 盖上
`trade_date=2026-11-22` 发成 21 条 `origin='rule'` 事件，被 agent 当成当日信号写进了笔记。
根因（只看时分不看星期）已在 `PulseEngine` / `WatchEvaluator` / `CollectQuoteSnapshot`
补上 `is_trading_day` 硬约束，本脚本负责把**存量污染**指出来。

口径：
- `event` 是 append-only 的**事实流，不删行、不改 type/subject**；
- 默认只打印，`--apply` 时才给这批事件的 `payload` 追加
  `"invalid": "non_trading_day"`（jsonb 合并，保留原有字段），便于下游忽略；
- 幂等：已带 `invalid` 标记的事件在 `--apply` 时跳过。

用法（在 backend/ 下）：

    .venv/Scripts/python.exe -m scripts.audit_rule_events            # 只读
    .venv/Scripts/python.exe -m scripts.audit_rule_events --apply    # 打标记
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import date
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import settings
from app.marketdata.domain.trading_days import is_trading_day

#: payload 里有交易日字段的来源；没带 trade_date 的事件（如 schedule / agent 自建）不参与
LIST_SQL = """
    select id, type, subject_type, subject_id,
           payload->>'trade_date' as trade_date,
           payload ? 'invalid' as marked,
           created_at
    from event
    where origin = 'rule' and payload ? 'trade_date'
    order by id
"""

MARK_SQL = """
    update event
    set payload = payload || '{"invalid": "non_trading_day"}'::jsonb
    where id = any(:ids)
"""


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="给非交易日事件打 invalid 标记（默认只读）")
    args = ap.parse_args()

    engine = create_async_engine(settings.database_url, future=True)
    async with engine.begin() as conn:
        rows = (await conn.execute(text(LIST_SQL))).all()

    bad: list = []
    unparsable = 0
    for row in rows:
        try:
            trade_date = date.fromisoformat(str(row.trade_date))
        except ValueError:
            unparsable += 1
            continue
        if not is_trading_day(trade_date):
            bad.append(row)

    print(f"origin='rule' 且带 trade_date 的事件：{len(rows)} 条")
    if unparsable:
        print(f"trade_date 无法解析、已跳过：{unparsable} 条")
    print(f"其中 trade_date 落在非交易日：{len(bad)} 条")
    if bad:
        by_date: dict[str, int] = {}
        for row in bad:
            key = str(row.trade_date)
            by_date[key] = by_date.get(key, 0) + 1
        print("按交易日汇总：" + "，".join(f"{k} × {v}" for k, v in sorted(by_date.items())))
        print("-" * 96)
        print(f"{'id':>6}  {'trade_date':<10}  {'type':<24}  {'subject':<28}  created_at")
        for row in bad:
            subject = f"{row.subject_type}:{row.subject_id}"
            mark = " [已标记]" if row.marked else ""
            print(
                f"{row.id:>6}  {row.trade_date:<10}  {row.type:<24}  "
                f"{subject:<28}  {row.created_at.isoformat()}{mark}"
            )
        print("-" * 96)

    if not args.apply:
        print("只读模式：未修改任何数据。加 --apply 给上述事件 payload 打 invalid=non_trading_day。")
        return 0

    pending = [row.id for row in bad if not row.marked]
    if not pending:
        print("没有需要标记的新事件。")
        return 0
    async with engine.begin() as conn:
        result = await conn.execute(text(MARK_SQL), {"ids": pending})
    print(f"已标记 {result.rowcount} 条事件（payload.invalid = non_trading_day），未删任何行。")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
