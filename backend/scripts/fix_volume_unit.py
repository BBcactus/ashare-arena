"""一次性把「按手入库」的成交量乘 100 归一成「股」（默认只读）。

覆盖两张表（`--what kline|auction|all`，默认 `all`）：

- `kline_daily.volume`（价用 `close`，额用 `amount`）；
- `auction_daily.auction_volume`（价用 `auction_price`，额用 `auction_amount`）。

背景（item 181）：2026-11-20 全市场 5572 根日线的 `volume` 是**手**（1 手 = 100 股），
与其它交易日的「股」口径不一致。来源是外部数据导入脚本
`scripts/import_from_longtou.py`（已随 `867037a`「与外部研究项目切割」删除）——
它自述「唯一的换算是百分数 ÷100」，`volume` 原样搬运；同一提交链上 `5026e69` 只补了
`index/kline/auction` 三表的 `change_pct ÷100`，**漏了 volume**。同一脚本还把
`2026-11-20` 与 `2026-11-24` 的 `auction_daily.auction_volume` 按手写入。

读路径 item 177 曾用 `amount/close` 兜底归一（`volume_unit_fixed_bars`）；owner 批准
回补后**已删掉读侧兜底**，本脚本修的是**事实行本身**。**默认 dry-run，`--apply` 才写**，
写前把要改的行导出到 `*.json` 备份。

判据（与采集守卫同源 `app/marketdata/domain/volume_unit.py`）：
- 只看 `volume > 0 且 price > 0 且 amount > 0` 的行；缺 `amount` 的老数据（90 年代）不参与、
  也不改——没有成交额就无法判断单位；
- `volume / (amount/price) < 0.02` 才算「按手」（正常行 ≈ 1，实测合法区间 0.89~2.85）；
- 其中 `0.005 ≤ ratio < 0.02` 视为**整百倍**误差 → ×100 修；
  `ratio < 0.005` 不是整百倍（可能是别的单位错），**单独列出不自动改**，交人工；
- 修完 ratio ≈ 1，复跑待改行为 0（幂等）。

用法（在 `backend/` 下）：

    .venv/Scripts/python.exe -m scripts.fix_volume_unit --what all            # 两张表只读盘点
    .venv/Scripts/python.exe -m scripts.fix_volume_unit --what auction --from 2026-11-20
    .venv/Scripts/python.exe -m scripts.fix_volume_unit --what all --apply    # 真的写库
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import Numeric, and_, literal, select, update

from app.marketdata.domain.volume_unit import VOLUME_UNIT_RATIO_MIN, volume_to_amount_ratio
from app.marketdata.infrastructure.models import AuctionDaily, KlineDaily
from app.shared.infra.db import dispose_engine, session_scope

#: 手 → 股的倍数
HUNDRED_FACTOR = 100
#: 整百倍误差的下界：再小就不是「漏乘 100」能解释的了（改用人工判断）
HANDS_RATIO_MIN = Decimal("0.005")
#: 导出备份的目录（与 cleanup_dirty_data.py 同一习惯：备份不提交，见 .gitignore）
BACKUP_DIR = _ROOT / "backups"


@dataclass(frozen=True, slots=True)
class VolumeTable:
    """一张「量 / 价 / 额」三列口径相同的表；两张表的列名不同，判据一致。"""

    name: str
    model: Any
    volume: Any
    price: Any
    amount: Any
    backup_prefix: str


KLINE = VolumeTable(
    name="kline_daily",
    model=KlineDaily,
    volume=KlineDaily.volume,
    price=KlineDaily.close,
    amount=KlineDaily.amount,
    backup_prefix="kline_volume_unit",
)
AUCTION = VolumeTable(
    name="auction_daily",
    model=AuctionDaily,
    volume=AuctionDaily.auction_volume,
    price=AuctionDaily.auction_price,
    amount=AuctionDaily.auction_amount,
    backup_prefix="auction_volume_unit",
)
TABLES: dict[str, VolumeTable] = {
    "kline": KLINE,
    "auction": AUCTION,
}


@dataclass(frozen=True, slots=True)
class SuspectRow:
    """一行待修数据（`volume` 是现值，`fixed` 是 ×100 后的值）。"""

    code: str
    trade_date: date
    volume: int
    price: Decimal
    amount: Decimal

    @property
    def ratio(self) -> Decimal | None:
        return volume_to_amount_ratio(self.volume, self.price, self.amount)

    @property
    def fixed(self) -> int:
        return self.volume * HUNDRED_FACTOR


def plan_fix(
    rows: list[SuspectRow],
) -> tuple[list[SuspectRow], list[SuspectRow]]:
    """把候选行分成「整百倍、可自动修」与「比例对不上、需人工」两组。

    `rows` 里混进正常行也不会误伤：正常行 ratio ≈ 1，两边都不进。
    """
    fixable: list[SuspectRow] = []
    manual: list[SuspectRow] = []
    for row in rows:
        ratio = row.ratio
        if ratio is None or ratio >= VOLUME_UNIT_RATIO_MIN:
            continue
        if ratio >= HANDS_RATIO_MIN:
            fixable.append(row)
        else:
            manual.append(row)
    return fixable, manual


def _parse_day(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise SystemExit(f"日期格式不对（要 YYYY-MM-DD）：{raw}") from exc


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="把按「手」入库的成交量乘 100 归一成「股」（默认 dry-run）"
    )
    parser.add_argument(
        "--what",
        choices=("kline", "auction", "all"),
        default="all",
        help="要处理的表：kline_daily / auction_daily / 两张都做（默认 all）",
    )
    parser.add_argument("--from", dest="beg", default=None, help="起始交易日（含），默认不设下界")
    parser.add_argument("--to", dest="end", default=None, help="结束交易日（含），默认不设上界")
    parser.add_argument("--codes", default=None, help="逗号分隔的 6 位代码，默认全市场")
    parser.add_argument("--limit", type=int, default=20, help="样例最多打印几行，默认 20")
    parser.add_argument(
        "--apply", action="store_true", help="真的写库（默认只读盘点）"
    )
    args = parser.parse_args(argv)
    args.beg = _parse_day(args.beg)
    args.end = _parse_day(args.end)
    args.codes = [code.strip() for code in (args.codes or "").split(",") if code.strip()]
    args.tables = list(TABLES.values()) if args.what == "all" else [TABLES[args.what]]
    return args


def _threshold(value: Decimal):
    """把阈值绑成**无精度** NUMERIC，供 `amount * 阈值` 用。

    `amount` 是 `Numeric(18,2)`，SQLAlchemy 会让右侧的 Decimal 继承这个精度，
    编译成 `::NUMERIC(18,2)`——`0.005` 到服务端会被四舍五入成 `0.01`，
    于是「整百倍」的下界变成 0.01，漏掉所有 ratio 恰好略小于 0.01 的行
    （2026-11-24 首次 `--apply` 只改了 763/5701 行，就是这个原因）。
    """
    return literal(value, Numeric())


def _where(table: VolumeTable, args: argparse.Namespace) -> list:
    """候选行的 SQL 条件：与 `plan_fix` 同一口径，只是先粗筛掉正常行。"""
    conditions = [
        table.volume > 0,
        table.price > 0,
        table.amount > 0,
        _volume_times_price(table) < table.amount * _threshold(VOLUME_UNIT_RATIO_MIN),
    ]
    if args.beg is not None:
        conditions.append(table.model.trade_date >= args.beg)
    if args.end is not None:
        conditions.append(table.model.trade_date <= args.end)
    if args.codes:
        conditions.append(table.model.code.in_(args.codes))
    return conditions


def _volume_times_price(table: VolumeTable):
    """`volume × price`：与 `amount` 同为「元」，比除法更稳（除法在 PG 里会按
    操作数 typmod 收敛精度，`amount/close` 曾直接 numeric overflow）。"""
    return table.volume * table.price


def _whole_hundred_condition(table: VolumeTable):
    """整百倍误差的 SQL 版：`amount × 0.005 ≤ volume × price < amount × 0.02`。"""
    return and_(
        _volume_times_price(table) >= table.amount * _threshold(HANDS_RATIO_MIN),
        _volume_times_price(table) < table.amount * _threshold(VOLUME_UNIT_RATIO_MIN),
    )


async def _load(table: VolumeTable, args: argparse.Namespace) -> list[SuspectRow]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(
                    table.model.code,
                    table.model.trade_date,
                    table.volume,
                    table.price,
                    table.amount,
                )
                .where(*_where(table, args))
                .order_by(table.model.trade_date, table.model.code)
            )
        ).all()
    return [
        SuspectRow(
            code=row[0],
            trade_date=row[1],
            volume=int(row[2]),
            price=Decimal(row[3]),
            amount=Decimal(row[4]),
        )
        for row in rows
    ]


def _print_rows(rows: list[SuspectRow], limit: int) -> None:
    for row in rows[:limit]:
        ratio = row.ratio
        if ratio is None:  # 理论上进不来（候选行都量额价齐全），留个话术防意外
            print(f"  {row.trade_date}  {row.code}  volume={row.volume}  ratio=无法判定")
            continue
        print(
            f"  {row.trade_date}  {row.code}  volume={row.volume} -> {row.fixed}"
            f"  amount/price={row.amount / row.price:.0f}  ratio={ratio:.4f}"
        )
    if len(rows) > limit:
        print(f"  ... 其余 {len(rows) - limit} 行略")


async def _fix_table(table: VolumeTable, args: argparse.Namespace) -> int:
    """处理一张表，返回「可自动修」的行数。"""
    print(f"== {table.name} ==")
    rows = await _load(table, args)
    if not rows:
        print("没有 volume 单位可疑的行")
        return 0

    fixable, manual = plan_fix(rows)
    by_date: dict[date, int] = {}
    for row in fixable:
        by_date[row.trade_date] = by_date.get(row.trade_date, 0) + 1

    print(f"候选：{len(rows)} 行（volume/(amount/price) < {VOLUME_UNIT_RATIO_MIN}）")
    print(f"  整百倍、可自动 ×{HUNDRED_FACTOR} 修：{len(fixable)} 行 / {len(by_date)} 个交易日")
    for trade_date, count in sorted(by_date.items()):
        print(f"    {trade_date}  {count} 行")
    if fixable:
        print("  样例（前 20 行）：")
        _print_rows(fixable, args.limit)
    if manual:
        print(
            f"  比例不是整百倍、**需人工判断**（ratio < {HANDS_RATIO_MIN}）：{len(manual)} 行，本脚本不动"
        )
        _print_rows(manual, args.limit)

    if not fixable or not args.apply:
        return len(fixable)

    BACKUP_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    backup = BACKUP_DIR / f"{table.backup_prefix}_{stamp}.json"
    backup.write_text(
        json.dumps(
            [
                {
                    "code": row.code,
                    "trade_date": row.trade_date.isoformat(),
                    "volume_before": row.volume,
                    "volume_after": row.fixed,
                    "amount": str(row.amount),
                    "price": str(row.price),
                }
                for row in fixable
            ],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"  备份：{backup}")

    async with session_scope() as session:
        result = await session.execute(
            update(table.model)
            .where(*_where(table, args), _whole_hundred_condition(table))
            .values({table.volume.key: table.volume * HUNDRED_FACTOR})
        )
    print(f"已更新 {result.rowcount} 行（volume ×{HUNDRED_FACTOR}）")
    return len(fixable)


async def _run(args: argparse.Namespace) -> int:
    try:
        total_fixable = 0
        for table in args.tables:
            total_fixable += await _fix_table(table, args)
        if total_fixable == 0:
            print("nothing to fix")
        elif not args.apply:
            print("dry run: nothing written; 确认后加 --apply 才写库")
        return 0
    finally:
        # 与查询同一个事件循环里释放连接池，避免 asyncpg "Event loop is closed" 噪声
        await dispose_engine()


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
