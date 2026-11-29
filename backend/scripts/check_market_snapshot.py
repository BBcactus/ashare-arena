"""Fingerprint protected market tables in a repeatable-read snapshot before/after cutover."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from sqlalchemy import text

from app.marketdata.infrastructure import models
from app.shared.infra.db import Base, get_engine


async def snapshot() -> dict:
    engine = get_engine()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            await conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
            names = {cls.__table__.name for cls in vars(models).values()
                     if isinstance(cls, type) and issubclass(cls, Base) and hasattr(cls, "__table__")}
            names.update((await conn.scalars(text(
                "SELECT tablename FROM pg_tables WHERE schemaname=current_schema() "
                "AND (tablename LIKE '%\\_bak\\_%' OR tablename IN ('trade_calendar','trading_calendar','candidates'))"
            ))).all())
            result = {}
            for name in sorted(names):
                quoted = conn.dialect.identifier_preparer.quote(name)
                columns = (await conn.execute(text(
                    "SELECT column_name,udt_name,is_nullable FROM information_schema.columns "
                    "WHERE table_schema=current_schema() AND table_name=:name ORDER BY ordinal_position"
                ), {"name": name})).all()
                keys = {c[0] for c in columns}
                group = next((k for k in ("trade_date", "as_of", "ingested_at") if k in keys), None)
                bucket = f"r.{group}::date" if group else "NULL::date"
                rows = await conn.execute(text(
                    f"SELECT {bucket} AS day, count(*), sum(hashtextextended(to_jsonb(r)::text, 0)::numeric), "
                    f"sum(hashtextextended(to_jsonb(r)::text, 1)::numeric) FROM {quoted} r GROUP BY 1 ORDER BY 1"
                ))
                indexes = await conn.scalars(text(
                    "SELECT indexdef FROM pg_indexes WHERE schemaname=current_schema() AND tablename=:name ORDER BY indexname"
                ), {"name": name})
                constraints = await conn.scalars(text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid=to_regclass(:name) ORDER BY conname"
                ), {"name": name})
                partitions = await conn.execute(text(
                    "SELECT p.relid::regclass::text,pg_get_expr(c.relpartbound,c.oid) "
                    "FROM pg_partition_tree(to_regclass(:name)) p JOIN pg_class c ON c.oid=p.relid ORDER BY 1"
                ), {"name": name})
                result[name] = {
                    "columns": [list(c) for c in columns],
                    "indexes": list(indexes),
                    "constraints": list(constraints),
                    "partitions": [list(row) for row in partitions],
                    "buckets": [[str(v) for v in row] for row in rows],
                }
            return result
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--save", type=Path)
    action.add_argument("--compare", type=Path)
    args = parser.parse_args()
    current = asyncio.run(snapshot())
    if args.save:
        with args.save.open("x", encoding="utf-8") as f:
            json.dump(current, f, ensure_ascii=False)
    else:
        expected = json.loads(args.compare.read_text("utf-8"))
        changed = [k for k in sorted(expected.keys() | current.keys()) if expected.get(k) != current.get(k)]
        if changed:
            raise SystemExit("Market content mismatch: " + ", ".join(changed))
    print(f"{len(current)} market tables checked")
