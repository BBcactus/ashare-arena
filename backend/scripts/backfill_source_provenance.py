"""给历史行补 `source`（P3.1，设计稿 §6.1.2）。

**默认不做任何回填**：迁移只加可空列，旧行 `source IS NULL` 是「来源未知」的
诚实表达。只有在运维明确知道某段时间的数据来自某个源时，才手动跑本脚本：

    python -m scripts.backfill_source_provenance --table kline_daily \\
        --source eastmoney --from 2026-11-01 --to 2026-11-30 --dry-run

约束：
- 只改 `source IS NULL` 的行，不覆盖已有来源；
- 只在指定表/日期范围内分批 UPDATE，避免一次锁全表；
- 不放进迁移：回填是运维决策，不是 schema 变更。
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import date

from sqlalchemy import text

from app.shared.infra.db import session_scope

#: 与迁移 `20261261_market_data_provenance` 一致；表名来自白名单，杜绝 SQL 注入。
TABLES = {
    "kline_daily": "trade_date",
    "index_kline": "trade_date",
    "quote_tick": "ts",
    "quote_book": "ts",
    "zt_pool": "trade_date",
    "zb_pool": "trade_date",
    "dt_pool": "trade_date",
    "auction_daily": "trade_date",
    "sector_daily": "trade_date",
    "sector_member": None,
    "stock_flow": "trade_date",
    "lhb_record": "trade_date",
    "lhb_seat": "trade_date",
    "margin_trade_daily": "trade_date",
    "pool_flow": "trade_date",
    "overseas_kline": "us_date",
    "emotion_daily": "trade_date",
}


def _parse_day(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


async def backfill(
    table: str,
    source: str,
    start: date | None,
    end: date | None,
    *,
    dry_run: bool,
    batch: int,
) -> int:
    date_col = TABLES[table]
    where = ["source IS NULL"]
    params: dict = {"source": source, "batch": batch}
    if date_col:
        if start is not None:
            where.append(f"{date_col} >= :start")
            params["start"] = start
        if end is not None:
            where.append(f"{date_col} <= :end")
            params["end"] = end
    clause = " AND ".join(where)
    if dry_run:
        sql = text(f"SELECT count(*) FROM {table} WHERE {clause}")
        async with session_scope() as session:
            return int((await session.execute(sql, params)).scalar_one())
    total = 0
    # 分批：ctid 定位，避免同一批重复选中（UPDATE 后 source 非空会自动退出条件）。
    sql = text(
        f"""
        UPDATE {table}
           SET source = :source
         WHERE ctid IN (
               SELECT ctid FROM {table}
                WHERE {clause}
                LIMIT :batch
         )
        """
    )
    async with session_scope() as session:
        while True:
            result = await session.execute(sql, params)
            affected = int(result.rowcount or 0)
            total += affected
            await session.commit()
            if affected == 0:
                break
    return total


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--table", required=True, choices=sorted(TABLES))
    parser.add_argument("--source", required=True)
    parser.add_argument("--from", dest="start", type=_parse_day)
    parser.add_argument("--to", dest="end", type=_parse_day)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--batch", type=int, default=5000)
    args = parser.parse_args()
    if args.table == "sector_member" and (args.start or args.end):
        parser.error("sector_member 没有日期列，不能按日期范围回填")
    count = asyncio.run(
        backfill(
            args.table,
            args.source,
            args.start,
            args.end,
            dry_run=args.dry_run,
            batch=args.batch,
        )
    )
    verb = "将更新" if args.dry_run else "已更新"
    print(f"{verb} {count} 行：{args.table} source={args.source}")


if __name__ == "__main__":
    main()
