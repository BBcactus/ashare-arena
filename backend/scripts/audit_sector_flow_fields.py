"""板块资金流字段自查：找「两列恒等」「全表常量」「与涨跌幅矛盾」的可疑组合。

起因（item 139，2026-11-23 三方对账）：`sector_flow_get` 的 `level.limit_up_count`
与 `up_count` 逐行相等（电子 476/476、银行 -0.21% 却 15 家涨停）——上游东财 clist/get
只有 f104/f105 = 上涨/下跌家数，旧映射把同两个 key 同时写进涨跌家数与涨跌停家数。
修完之后需要一个能反复跑的自查，防止再出现「字段 A 只是字段 B 的别名」。

检查项（只报可疑，不判定真假）：
1. 覆盖率：每列非空行数——历史 `sector_daily.up_count/down_count/amount` 全 NULL 就是这么发现的；
2. 两列恒等：两列非空掩码相同且逐行相等（≥2 行），典型是同一个上游 key 写了两次；
3. 全表常量：非空且只有一个取值（≥10 行），来源缺失被写成 0 时会这样；
4. 方向矛盾：`up_count > down_count` 但板块跌，或反之（指数市值加权，允许背离，标「可疑」）；
5. `zt_count > up_count`：涨停家数不可能超过上涨家数。

用法（在 `backend/` 下，只读，不改库）：
    .venv/Scripts/python.exe -m scripts.audit_sector_flow_fields
    .venv/Scripts/python.exe -m scripts.audit_sector_flow_fields --date 2026-11-23 --kind industry
    .venv/Scripts/python.exe -m scripts.audit_sector_flow_fields --strict   # 有可疑项时退出码 1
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

from sqlalchemy import select

from app.marketdata.infrastructure.models import SectorDaily, SectorFlowDaily
from app.shared.infra.db import dispose_engine, session_scope

# 只审计数值列；board_code/kind/board_name/source/ingested_at 是标识不是观测值
DAILY_COLS = (
    "amount",
    "share",
    "rank_pct",
    "crowd",
    "share_delta",
    "up_count",
    "down_count",
    "main_net",
    "zt_count",
)
FLOW_COLS = (
    "main_net",
    "main_pct",
    "small_net",
    "mid_net",
    "big_net",
    "super_net",
    "close",
    "change_pct",
)


def _coverage(rows: list[dict], cols: tuple[str, ...]) -> dict[str, int]:
    return {col: sum(1 for row in rows if row.get(col) is not None) for col in cols}


def _identical_pairs(rows: list[dict], cols: tuple[str, ...]) -> list[str]:
    """两列非空掩码相同且逐行相等 → 大概率是一个上游 key 写了两次。"""
    found: list[str] = []
    for i, left in enumerate(cols):
        for right in cols[i + 1 :]:
            non_null = [
                row for row in rows if row.get(left) is not None and row.get(right) is not None
            ]
            if len(non_null) < 2:
                continue
            same_mask = all(
                (row.get(left) is None) == (row.get(right) is None) for row in rows
            )
            if same_mask and all(row[left] == row[right] for row in non_null):
                found.append(f"{left} == {right}（{len(non_null)} 行逐行相等）")
    return found


def _constant_cols(rows: list[dict], cols: tuple[str, ...], min_rows: int = 10) -> list[str]:
    found: list[str] = []
    for col in cols:
        values = [row[col] for row in rows if row.get(col) is not None]
        if len(values) >= min_rows and len(set(values)) == 1:
            found.append(f"{col} 全表恒为 {values[0]}（{len(values)} 行）")
    return found


def _direction_conflicts(daily: list[dict], flows: dict[str, dict]) -> list[str]:
    found: list[str] = []
    for row in daily:
        up, down = row.get("up_count"), row.get("down_count")
        flow = flows.get(row["board_code"])
        change = flow.get("change_pct") if flow else None
        if up is None or down is None or change is None or up == down:
            continue
        if (up > down and change < 0) or (up < down and change > 0):
            found.append(
                f"{row['board_code']} {row['board_name']}: up={up} down={down} "
                f"change={change}（家数与涨跌方向背离，市值加权可解释，仅提示）"
            )
    return found


def _zt_over_up(daily: list[dict]) -> list[str]:
    return [
        f"{row['board_code']} {row['board_name']}: zt_count={row['zt_count']} > up_count={row['up_count']}"
        for row in daily
        if row.get("zt_count") is not None
        and row.get("up_count") is not None
        and row["zt_count"] > row["up_count"]
    ]


def _as_dict(obj, cols: tuple[str, ...]) -> dict:
    return {col: getattr(obj, col) for col in cols}


async def _load(day: date | None, kind: str) -> tuple[date, list[dict], dict[str, dict]]:
    async with session_scope() as session:
        if day is None:
            day = await session.scalar(
                select(SectorDaily.trade_date)
                .where(SectorDaily.kind == kind)
                .order_by(SectorDaily.trade_date.desc())
                .limit(1)
            )
        if day is None:
            raise SystemExit(f"本地库没有 {kind} 板块数据")
        daily_rows = (
            await session.execute(
                select(SectorDaily).where(
                    SectorDaily.trade_date == day, SectorDaily.kind == kind
                )
            )
        ).scalars().all()
        flow_rows = (
            await session.execute(
                select(SectorFlowDaily).where(SectorFlowDaily.trade_date == day)
            )
        ).scalars().all()
    daily = [_as_dict(row, DAILY_COLS) | {"board_code": row.board_code, "board_name": row.board_name} for row in daily_rows]
    flows = {
        row.board_code: _as_dict(row, FLOW_COLS) | {"board_code": row.board_code}
        for row in flow_rows
    }
    return day, daily, flows


def _report(day: date, kind: str, daily: list[dict], flows: dict[str, dict]) -> int:
    print(f"\n== {day} {kind}：sector_daily {len(daily)} 行 / sector_flow_daily {len(flows)} 行 ==")
    if not daily:
        print("  无数据")
        return 0
    suspicious = 0
    coverage = _coverage(daily, DAILY_COLS)
    empty = [f"{col}={count}" for col, count in coverage.items() if count < len(daily)]
    print("  覆盖率：" + ("全部有值" if not empty else "；".join(empty) + f"（共 {len(daily)} 行）"))

    pairs = _identical_pairs(daily, DAILY_COLS)
    constants = _constant_cols(daily, DAILY_COLS)
    conflicts = _direction_conflicts(daily, flows)
    zt_bad = _zt_over_up(daily)
    for title, items in (
        ("两列恒等", pairs),
        ("全表常量", constants),
        ("家数与涨跌方向背离", conflicts),
        ("涨停家数 > 上涨家数", zt_bad),
    ):
        if items:
            suspicious += len(items)
            print(f"  [{title}] {len(items)} 条")
            for item in items[:30]:
                print(f"    - {item}")
    if suspicious == 0:
        print("  未发现可疑组合")
    return suspicious


async def _run(args: argparse.Namespace) -> int:
    kinds = (args.kind,) if args.kind else ("industry", "concept")
    total = 0
    try:
        for kind in kinds:
            day, daily, flows = await _load(
                date.fromisoformat(args.date) if args.date else None, kind
            )
            total += _report(day, kind, daily, flows)
    finally:
        await dispose_engine()
    return 1 if args.strict and total else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="板块资金流字段自查（只读）")
    parser.add_argument("--date", default=None, help="交易日 YYYY-MM-DD（默认最新）")
    parser.add_argument("--kind", default=None, choices=("industry", "concept"))
    parser.add_argument("--strict", action="store_true", help="有可疑项时退出码 1")
    return asyncio.run(_run(parser.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
