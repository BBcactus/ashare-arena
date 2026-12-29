"""导出龙虎榜别名/画像参考数据（item 390）。

为什么需要导出：`lhb_seat_alias` / `lhb_alias_seat` / `lhb_alias_profile` 是人工维护的
参考数据，没有任何代码路径能从东财重新生成；`lhb_seat_stats` 虽然可重算，但新环境没有
`lhb_record` + `lhb_seat` 原始历史。不导出这三张别名表，新环境启动后
`dragon_tiger_get(view=seats)` 只能看到东财营业部全名，读不到游资别名与 grade。

导出范围（约 850 行，单个 JSON）：
- `lhb_seat_alias` / `lhb_alias_seat` / `lhb_alias_profile` 全量；
- `lhb_seat_stats` 只取最新 `as_of_date` 的整批（每日 job 会写一整批，按日期分版）。

**不导出** `lhb_record` / `lhb_seat` 原始历史：可重采（`sync_marketdata --what lhb`）、体量大。
时间戳列（`created_at` / `updated_at` / `ingested_at`）也不导出，灌入时由数据库
`server_default now()` 重新生成——归档数据的入库时刻应是「灌进这个环境」的时刻。

产出文件默认与 `holidays.json` 同目录：`app/marketdata/infrastructure/lhb_seed.json`，
启动时由 `app.marketdata.infrastructure.lhb_seed.seed_lhb_reference()` 幂等灌入。

用法（在 `backend/` 下）：
    python -m scripts.export_lhb_seed              # 写默认路径
    python -m scripts.export_lhb_seed --dry-run    # 只打印行数，不写文件
    python -m scripts.export_lhb_seed --out /tmp/lhb_seed.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.marketdata.infrastructure.models import (
    LhbAliasProfile,
    LhbAliasSeat,
    LhbSeatAlias,
    LhbSeatStats,
)
from app.shared.infra.db import dispose_engine, session_scope

DEFAULT_OUT = (
    _ROOT / "app" / "marketdata" / "infrastructure" / "lhb_seed.json"
)

#: 表名 → (ORM 模型, 不导出的服务端时间戳列, 稳定排序用的主键列)
_EXPORT_SPECS: tuple[tuple[str, Any, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "lhb_seat_alias",
        LhbSeatAlias,
        ("created_at", "ingested_at"),
        ("seat_code",),
    ),
    (
        "lhb_alias_seat",
        LhbAliasSeat,
        ("created_at", "ingested_at"),
        ("alias", "seat_code"),
    ),
    (
        "lhb_alias_profile",
        LhbAliasProfile,
        ("updated_at", "ingested_at"),
        ("alias",),
    ),
    (
        "lhb_seat_stats",
        LhbSeatStats,
        ("ingested_at",),
        ("seat_code", "as_of_date"),
    ),
)

SEED_VERSION = 2


def _json_value(value: Any) -> Any:
    """Decimal 用字符串保精度，日期用 ISO；JSONB 的 list/dict 原样保留。"""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _row_payload(model: Any, row: Any, skip: tuple[str, ...]) -> dict[str, Any]:
    return {
        column.name: _json_value(getattr(row, column.name))
        for column in model.__table__.columns
        if column.name not in skip
    }


async def _collect() -> dict[str, Any]:
    tables: dict[str, list[dict[str, Any]]] = {}
    async with session_scope() as session:
        for name, model, skip, order_by in _EXPORT_SPECS:
            stmt = select(model)
            if name == "lhb_seat_stats":
                latest = (
                    await session.execute(select(func.max(model.as_of_date)))
                ).scalar()
                if latest is None:
                    raise RuntimeError(
                        "lhb_seat_stats 为空：先跑 backfill_lhb_seat_stats.py 再导出"
                    )
                stmt = stmt.where(model.as_of_date == latest)
            stmt = stmt.order_by(*(getattr(model, column) for column in order_by))
            rows = (await session.execute(stmt)).scalars().all()
            tables[name] = [_row_payload(model, row, skip) for row in rows]

    database = make_url(settings.database_url).database or "unknown"
    return {
        "version": SEED_VERSION,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source_database": database,
        "seat_stats_as_of_date": tables["lhb_seat_stats"][0]["as_of_date"],
        "counts": {name: len(rows) for name, rows in tables.items()},
        "tables": tables,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="导出龙虎榜别名/画像参考数据")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="输出路径")
    parser.add_argument("--dry-run", action="store_true", help="只打印行数，不写文件")
    return parser.parse_args(argv)


async def _run(args: argparse.Namespace) -> int:
    payload = await _collect()
    counts = payload["counts"]
    print(
        "导出："
        + " / ".join(f"{name}={count}" for name, count in counts.items())
        + f"（seat_stats as_of={payload['seat_stats_as_of_date']}）"
    )
    if args.dry_run:
        return 0
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",  # 仓库 blob 用 LF（Windows 上默认会写 CRLF，换台机器重导就全是 diff）
    )
    print(f"已写入 {out}（{out.stat().st_size} bytes）")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    async def _main() -> int:
        try:
            return await _run(args)
        finally:
            await dispose_engine()

    return asyncio.run(_main())


if __name__ == "__main__":
    raise SystemExit(main())
