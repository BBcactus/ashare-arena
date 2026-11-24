"""一次性把两融历史行的金额从「亿元」换算成契约口径「元」（item 155）。

**背景**：2026-11-19 的旧 importer（`backend/scripts/import_from_longtou.py`，已删除）把源库
的**亿元**值原样写进 `margin_north_daily`；2026-11-20 起新生产者
（`EastmoneyAdapter.get_margin_trades`）写的是**元**。契约（`docs/data-model.md`）是元，
所以 11-06 ~ 11-18 的 9 行历史值混了单位。读侧只取最新一行，页面看不出来；历史对比 /
回测会直接差 1e8 倍。

**判据**（与 `app/marketdata/domain/models.py:margin_amounts_look_yuan` 同一口径）：
非空金额的绝对值都 >= `MARGIN_YUAN_FLOOR`（10 亿元，1e9）才算「元」。亿元行 ≈ 2e4，
元行 ≈ 2e12，量级差 8 个数量级，中间没有灰色地带。三列全 NULL 的行（11-09）不是单位
问题，原样保留。

**幂等**：换算后金额 ×1e8 必然 >= 1e9，再跑一次待改行数为 0；`--apply` 之后会重读复核。

**为什么不塞进迁移**：这是历史数据订正，不是 schema 变更；迁移会在所有环境（含已经
手工修过的库）无条件重放，把「已修」的行再乘一次。脚本带 dry-run，跑没跑过一眼能看出。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.fix_margin_history_units            # 只读盘点（默认）
    .venv/Scripts/python.exe -m scripts.fix_margin_history_units --apply    # 真改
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

from sqlalchemy import text

from app.marketdata.domain.models import (
    MARGIN_YUAN_FLOOR,
    margin_amounts_look_yuan,
)
from app.shared.infra.db import dispose_engine, session_scope

#: `margin_north_daily` 在 item 148 改名成 `margin_trade_daily`；dev 库里可能还停在旧名，
#: 两种都要认（RENAME 不改行，修哪张都对）。
MARGIN_TABLES = ("margin_trade_daily", "margin_north_daily")

AMOUNT_COLUMNS = ("margin_balance", "margin_finance", "margin_securities")

#: 亿元 → 元
YI = Decimal(100_000_000)
#: 换算后（以及本来就该在）这个区间外的值既不像元也不像亿元：不动，单独报出来人工看。
YUAN_MAX = Decimal(100_000_000_000_000)  # 100 万亿


def plan_margin_fix(
    rows: list[tuple],
) -> tuple[
    list[tuple[date, tuple[Decimal | None, ...], tuple[Decimal | None, ...]]],
    list[date],
    list[tuple[date, tuple[Decimal | None, ...], str]],
]:
    """把整表行分成三组：待换算 / 已合口径 / 可疑。

    `rows` 每项是 `(trade_date, margin_balance, margin_finance, margin_securities)`。
    返回 `(pending, already, suspect)`：
    - `pending`：`(日期, 旧三元组, 新三元组)`，新值 = 旧值 ×1e8；
    - `already`：已经像元，或三列全 NULL（没有值可换算）；
    - `suspect`：×1e8 后仍不在 `[MARGIN_YUAN_FLOOR, YUAN_MAX]`，脚本不动、由人判断。
    """
    pending: list[tuple[date, tuple[Decimal | None, ...], tuple[Decimal | None, ...]]] = []
    already: list[date] = []
    suspect: list[tuple[date, tuple[Decimal | None, ...], str]] = []
    for trade_date, *raw in rows:
        old = tuple(raw)
        if margin_amounts_look_yuan(*old):
            too_big = [value for value in old if value is not None and abs(value) > YUAN_MAX]
            if too_big:
                suspect.append((trade_date, old, f"超过 {YUAN_MAX}，不像单日两融余额"))
            else:
                already.append(trade_date)
            continue
        new = tuple(None if value is None else value * YI for value in old)
        if all(
            value is None or MARGIN_YUAN_FLOOR <= abs(value) <= YUAN_MAX for value in new
        ):
            pending.append((trade_date, old, new))
        else:
            suspect.append((trade_date, old, f"×1e8 后仍不在 [{MARGIN_YUAN_FLOOR}, {YUAN_MAX}]"))
    return pending, already, suspect


def _fmt(amounts: tuple[Decimal | None, ...]) -> str:
    return ", ".join("NULL" if value is None else str(value) for value in amounts)


async def _resolve_table(session) -> str | None:
    for name in MARGIN_TABLES:
        found = await session.scalar(text("select to_regclass(:name)"), {"name": name})
        if found is not None:
            return name
    return None


async def _read_rows(session, table: str) -> list[tuple]:
    columns = ", ".join(("trade_date", *AMOUNT_COLUMNS))
    result = await session.execute(text(f"select {columns} from {table} order by trade_date"))
    return [tuple(row) for row in result.all()]


async def _run(*, apply: bool) -> int:
    try:
        return await _fix(apply=apply)
    finally:
        # 与查询在同一个事件循环里释放连接池，避免 asyncpg "Event loop is closed" 噪声
        await dispose_engine()


async def _fix(*, apply: bool) -> int:
    async with session_scope() as session:
        table = await _resolve_table(session)
        if table is None:
            print(f"找不到两融表（{' / '.join(MARGIN_TABLES)}），无事可做")
            return 1

        rows = await _read_rows(session, table)
        pending, already, suspect = plan_margin_fix(rows)
        print(f"{table}：共 {len(rows)} 行")
        print(f"  已合口径 / 全 NULL：{len(already)} 行")
        print(f"  待换算（亿元 → 元，×1e8）：{len(pending)} 行")
        for trade_date, old, new in pending:
            print(f"    {trade_date}  [{_fmt(old)}]  ->  [{_fmt(new)}]")
        if suspect:
            print(f"  可疑、保留不动：{len(suspect)} 行")
            for trade_date, old, reason in suspect:
                print(f"    {trade_date}  [{_fmt(old)}]  {reason}")

        if not pending:
            print("nothing to convert")
            return 1 if suspect else 0
        if not apply:
            print("dry run: nothing written; re-run with --apply to convert")
            return 0

        for trade_date, _old, new in pending:
            await session.execute(
                text(
                    f"update {table} set "
                    + ", ".join(f"{column} = :{column}" for column in AMOUNT_COLUMNS)
                    + " where trade_date = :trade_date"
                ),
                dict(zip(AMOUNT_COLUMNS, new, strict=True)) | {"trade_date": trade_date},
            )
        await session.commit()
        print(f"updated {len(pending)} rows")

        # 复核：用同一套判据重读，必须 0 待改（幂等）
        remaining, _already, _suspect = plan_margin_fix(await _read_rows(session, table))
        print(f"verify: 剩余待换算 {len(remaining)} 行")
        if remaining:
            print("ERROR: 换算后仍有待改行（判据或写入有问题）")
            return 1
        return 1 if suspect else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    args = parser.parse_args(argv)
    return asyncio.run(_run(apply=args.apply))


if __name__ == "__main__":
    raise SystemExit(main())
