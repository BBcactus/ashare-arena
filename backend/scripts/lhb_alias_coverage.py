"""龙虎榜别名覆盖巡检：头部活跃席位还有谁没进 `lhb_seat_alias`。

用途：
- 只读报告（默认）：按最近 N 天的上榜活跃度排序，打印覆盖率与头部缺口；
- `--write-seed`：把缺口席位的机械派生别名追加进 `lhb_seed.json`（不改数据库）。
  别名是人工维护的知识资产，自动派生行只做「展示别名」兜底，source 固定为
  `auto:seat_name`、confidence 0.3，且不生成 `lhb_alias_profile`。

用法（在 `backend/` 下，需连 DB）：
    python -m scripts.lhb_alias_coverage
    python -m scripts.lhb_alias_coverage --head 100 --json
    python -m scripts.lhb_alias_coverage --write-seed
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import func, select

from app.marketdata.application.lhb_alias import SeatAliasCandidate, alias_candidates
from app.marketdata.infrastructure.lhb_seed import SEED_PATH
from app.marketdata.infrastructure.models import LhbSeat, LhbSeatAlias
from app.shared.infra.db import dispose_engine, session_scope
from scripts.export_lhb_seed import SEED_VERSION

AUTO_SOURCE = "auto:seat_name"
AUTO_CONFIDENCE = "0.3000"
AUTO_NOTE = "由营业部全名自动派生，非游资身份；待人工确认后补 style/画像"


async def _collect(days: int) -> tuple[list[dict[str, Any]], set[str], date]:
    event_key = func.concat(LhbSeat.trade_date, "|", LhbSeat.code)
    async with session_scope() as session:
        latest = (await session.execute(select(func.max(LhbSeat.trade_date)))).scalar()
        if latest is None:
            return [], set(), date.today()
        start = latest - timedelta(days=days)
        rows = (
            await session.execute(
                select(
                    LhbSeat.seat_code,
                    func.max(LhbSeat.seat_name).label("seat_name"),
                    func.count(func.distinct(event_key)).label("n_events"),
                    func.sum(LhbSeat.buy).label("buy_amt"),
                )
                .where(
                    LhbSeat.seat_code.is_not(None),
                    func.lower(LhbSeat.seat_type) == "normal",
                    LhbSeat.trade_date >= start,
                )
                .group_by(LhbSeat.seat_code)
            )
        ).all()
        mapped = set(
            (await session.execute(select(LhbSeatAlias.seat_code))).scalars().all()
        )
    return (
        [
            {
                "seat_code": row.seat_code,
                "seat_name": row.seat_name,
                "n_events": row.n_events,
                "buy_amt": row.buy_amt,
            }
            for row in rows
        ],
        mapped,
        latest,
    )


def _activity_key(row: dict[str, Any]) -> tuple[int, Decimal, str]:
    buy_amt = Decimal(str(row.get("buy_amt") or 0))
    return (-int(row["n_events"]), -buy_amt, str(row["seat_code"]))


def _coverage(rows: list[dict[str, Any]], mapped: set[str]) -> dict[str, Any]:
    ordered = sorted(rows, key=_activity_key)
    total = len(ordered)
    covered = sum(1 for row in ordered if row["seat_code"] in mapped)
    top = {}
    for head in (50, 100, 200):
        chunk = ordered[:head]
        top[str(head)] = {
            "covered": sum(1 for row in chunk if row["seat_code"] in mapped),
            "missing": sum(1 for row in chunk if row["seat_code"] not in mapped),
        }
    return {"active_seats": total, "mapped": covered, "top": top}


def _seed_rows(
    candidates: list[SeatAliasCandidate], days: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    aliases: list[dict] = []
    members: list[dict] = []
    for item in candidates:
        note = f"{AUTO_NOTE}（{days} 日活跃榜第 {item.activity_rank} 名）"
        aliases.append(
            {
                "seat_code": item.seat_code,
                "alias": item.alias,
                "style": None,
                "confidence": AUTO_CONFIDENCE,
                "source": AUTO_SOURCE,
                "valid_from": None,
                "valid_to": None,
                "note": note,
            }
        )
        members.append(
            {
                "alias": item.alias,
                "seat_code": item.seat_code,
                "seat_name": item.seat_name,
                "source": AUTO_SOURCE,
                "confidence": AUTO_CONFIDENCE,
                "note": note,
            }
        )
    return aliases, members


def _write_seed(aliases: list[dict], members: list[dict]) -> tuple[int, int]:
    payload = json.loads(SEED_PATH.read_text(encoding="utf-8"))
    tables = payload["tables"]
    existing_codes = {row["seat_code"] for row in tables["lhb_seat_alias"]}
    existing_pairs = {(row["alias"], row["seat_code"]) for row in tables["lhb_alias_seat"]}
    new_aliases = [row for row in aliases if row["seat_code"] not in existing_codes]
    new_members = [
        row for row in members if (row["alias"], row["seat_code"]) not in existing_pairs
    ]
    if not new_aliases and not new_members:
        return 0, 0
    tables["lhb_seat_alias"] = sorted(
        [*tables["lhb_seat_alias"], *new_aliases], key=lambda row: row["seat_code"]
    )
    tables["lhb_alias_seat"] = sorted(
        [*tables["lhb_alias_seat"], *new_members],
        key=lambda row: (row["alias"], row["seat_code"]),
    )
    payload["version"] = SEED_VERSION
    payload["generated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    payload["counts"] = {name: len(rows) for name, rows in tables.items()}
    SEED_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return len(new_aliases), len(new_members)


async def _run(args: argparse.Namespace) -> int:
    rows, mapped, latest = await _collect(args.days)
    candidates = alias_candidates(rows, existing_codes=mapped, head=args.head)
    coverage = _coverage(rows, mapped)
    print(
        f"截至 {latest} 近 {args.days} 天活跃席位 {coverage['active_seats']}，"
        f"已映射 {coverage['mapped']}；"
        + " / ".join(
            f"top{head} 缺 {item['missing']}"
            for head, item in coverage["top"].items()
        )
        + f"；可派生别名缺口 {len(candidates)}"
    )
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "seat_code": item.seat_code,
                        "seat_name": item.seat_name,
                        "alias": item.alias,
                        "n_events": item.n_events,
                        "buy_amt": None
                        if item.buy_amt is None
                        else str(item.buy_amt),
                    }
                    for item in candidates
                ],
                ensure_ascii=False,
                indent=2,
            )
        )
    if args.write_seed:
        aliases, members = _seed_rows(candidates, args.days)
        added_alias, added_member = _write_seed(aliases, members)
        print(f"lhb_seed.json 追加：lhb_seat_alias={added_alias} / lhb_alias_seat={added_member}")
    return 0


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="龙虎榜别名覆盖巡检")
    parser.add_argument("--days", type=int, default=90, help="活跃度统计窗口（自然日）")
    parser.add_argument("--head", type=int, default=100, help="头部活跃席位口径（前 N 名）")
    parser.add_argument("--json", action="store_true", help="打印候选明细 JSON")
    parser.add_argument(
        "--write-seed",
        action="store_true",
        help="把候选追加进 lhb_seed.json（不写数据库）",
    )
    return parser.parse_args(argv)


async def _main() -> int:
    try:
        return await _run(_parse_args())
    finally:
        await dispose_engine()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
