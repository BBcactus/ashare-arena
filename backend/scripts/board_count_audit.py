"""连板数自证：用 `kline_daily` 自己数连板，与 `zt_pool.limit_days` 全量对拍（**只读，不写库**）。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.board_count_audit                # 最近 5 个交易日
    .venv/Scripts/python.exe -m scripts.board_count_audit --date 2026-11-24
    .venv/Scripts/python.exe -m scripts.board_count_audit --days 10 --json /tmp/board.json

口径见 `app/marketdata/domain/board_count.py` 与 `docs/data-model.md` 的「连板数口径」：
涨停价 = `round(昨收 × (1 + 板块涨跌幅), 2)`；除权除息日按上游 `change_pct` 兜底；
停牌日不打断连板（按该股自己的相邻日线回溯）。

退出码：0 = 对拍完成（不一致只报告不判失败）；1 = 读取失败；2 = `--fail-on-mismatch` 且有不一致。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import select

from app.marketdata.domain.board_count import (
    DailyBar,
    count_consecutive_limit_up,
    guess_mismatch_cause,
)
from app.marketdata.infrastructure.models import KlineDaily, ZtPool
from app.shared.infra.db import dispose_engine, session_scope

#: 回溯窗口：连板很少超过 30 个交易日，留 200 个自然日足够，也避免拉全历史。
LOOKBACK_DAYS = 200


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="连板数自证对拍（只读）")
    parser.add_argument("--date", default=None, help="只对拍这一天 YYYY-MM-DD")
    parser.add_argument("--days", type=int, default=5, help="回看 zt_pool 最近几个交易日（默认 5）")
    parser.add_argument("--limit", type=int, default=20, help="明细最多展示多少条（默认 20）")
    parser.add_argument("--json", default=None, help="把完整结果写到这个 JSON 文件")
    parser.add_argument(
        "--fail-on-mismatch",
        action="store_true",
        help="有不一致时退出码 2（默认只报告）",
    )
    return parser.parse_args(argv)


async def _load(session, target_date: date | None, days: int):
    if target_date is not None:
        dates = [target_date]
    else:
        rows = (
            await session.execute(
                select(ZtPool.trade_date)
                .distinct()
                .order_by(ZtPool.trade_date.desc())
                .limit(days)
            )
        ).scalars().all()
        dates = sorted(rows)

    pool_rows = (
        await session.execute(
            select(
                ZtPool.trade_date,
                ZtPool.code,
                ZtPool.name,
                ZtPool.limit_days,
                ZtPool.price,
                ZtPool.change_pct,
            )
            .where(ZtPool.trade_date.in_(dates))
            .order_by(ZtPool.trade_date, ZtPool.code)
        )
    ).all()

    codes = sorted({row.code for row in pool_rows})
    start = min(dates) - timedelta(days=LOOKBACK_DAYS)
    bars_by_code: dict[str, list[DailyBar]] = defaultdict(list)
    if codes:
        bar_rows = (
            await session.execute(
                select(
                    KlineDaily.code,
                    KlineDaily.trade_date,
                    KlineDaily.close,
                    KlineDaily.change_pct,
                )
                .where(
                    KlineDaily.code.in_(codes),
                    KlineDaily.trade_date >= start,
                    KlineDaily.trade_date <= max(dates),
                )
                .order_by(KlineDaily.code, KlineDaily.trade_date)
            )
        ).all()
        for code, trade_date, close, change_pct in bar_rows:
            bars_by_code[code].append(
                DailyBar(trade_date=trade_date, close=close, change_pct=change_pct)
            )

    market_dates = sorted(
        (
            await session.execute(
                select(KlineDaily.trade_date)
                .distinct()
                .where(
                    KlineDaily.trade_date >= start,
                    KlineDaily.trade_date <= max(dates),
                )
            )
        ).scalars().all()
    )
    return dates, pool_rows, bars_by_code, market_dates


def _audit(dates, pool_rows, bars_by_code, market_dates, limit: int) -> dict:
    per_date: list[dict] = []
    mismatches: list[dict] = []
    causes: dict[str, int] = defaultdict(int)
    fallback_days = 0
    fallback_codes: set[str] = set()
    suspension_gaps = 0
    suspension_codes: set[str] = set()
    upstream_missing = 0

    for trade_date in dates:
        rows = [r for r in pool_rows if r.trade_date == trade_date]
        consistent = 0
        for row in rows:
            if row.limit_days is None:
                upstream_missing += 1
                continue
            result = count_consecutive_limit_up(
                row.code,
                bars_by_code.get(row.code, []),
                as_of=trade_date,
                name=row.name,
                market_dates=market_dates,
            )
            for day in result.days:
                if day.matched_by == "change_pct":
                    fallback_days += 1
                    fallback_codes.add(row.code)
                if day.skipped_sessions:
                    suspension_gaps += 1
                    suspension_codes.add(row.code)
            if result.count == row.limit_days:
                consistent += 1
                continue
            cause = guess_mismatch_cause(row.limit_days, result)
            causes[cause] += 1
            mismatches.append(
                {
                    "trade_date": trade_date.isoformat(),
                    "code": row.code,
                    "name": row.name,
                    "upstream": row.limit_days,
                    "computed": result.count,
                    "cause": cause,
                    "detail": result.break_detail,
                    "matched_by": [d.matched_by for d in result.days],
                }
            )
        total = sum(1 for r in rows if r.limit_days is not None)
        per_date.append(
            {
                "trade_date": trade_date.isoformat(),
                "upstream_rows": len(rows),
                "compared": total,
                "consistent": consistent,
                "mismatched": total - consistent,
                "upstream_missing": len(rows) - total,
                "rate": round(consistent / total, 6) if total else None,
            }
        )

    return {
        "schema": "board_count_audit/v1",
        "dates": [d.isoformat() for d in dates],
        "per_date": per_date,
        "total_compared": sum(d["compared"] for d in per_date),
        "total_consistent": sum(d["consistent"] for d in per_date),
        "total_mismatched": len(mismatches),
        "upstream_missing": upstream_missing,
        "consistency_rate": (
            round(sum(d["consistent"] for d in per_date) / max(sum(d["compared"] for d in per_date), 1), 6)
        ),
        "causes": dict(sorted(causes.items(), key=lambda kv: -kv[1])),
        "change_pct_fallback_days": fallback_days,
        "change_pct_fallback_codes": sorted(fallback_codes),
        "suspension_gap_days": suspension_gaps,
        "suspension_gap_codes": sorted(suspension_codes),
        "mismatches": mismatches[:limit],
        "mismatches_total": len(mismatches),
    }


def _print_report(report: dict) -> None:
    print("== 连板数自证对拍（只读）==")
    print("口径：涨停价 = round(昨收 × (1 + 板块涨跌幅), 2)；除权日按 change_pct 兜底；停牌不打断连板")
    print(f"交易日：{', '.join(report['dates'])}")
    print()
    for row in report["per_date"]:
        rate = "—" if row["rate"] is None else f"{row['rate']:.2%}"
        print(
            f"[{row['trade_date']}] 上游 {row['compared']} 只 · 一致 {row['consistent']} · "
            f"不一致 {row['mismatched']} · 上游缺值 {row['upstream_missing']} · 一致率 {rate}"
        )
    print()
    print(
        f"合计：比对 {report['total_compared']} 只 · 一致 {report['total_consistent']} · "
        f"不一致 {report['total_mismatched']} · 一致率 {report['consistency_rate']:.2%}"
    )
    print(
        f"兜底/停牌：change_pct 兜底 {report['change_pct_fallback_days']} 天"
        f"（{len(report['change_pct_fallback_codes'])} 只）；连板段跨停牌日 "
        f"{report['suspension_gap_days']} 处（{len(report['suspension_gap_codes'])} 只）"
    )
    if report["causes"]:
        print("成因分布：" + "；".join(f"{k} {v}" for k, v in report["causes"].items()))
    print()
    if report["mismatches"]:
        print(f"不一致明细（前 {len(report['mismatches'])} / {report['mismatches_total']} 条）")
        print(f"{'代码':<8}{'名称':<12}{'日期':<12}{'上游':>4}{'自算':>4}  {'成因':<22}说明")
        for item in report["mismatches"]:
            name = item["name"] or ""
            print(
                f"{item['code']:<8}{name:<12}{item['trade_date']:<12}"
                f"{item['upstream']:>4}{item['computed']:>4}  {item['cause']:<22}"
                f"{item['detail'] or ''}"
            )
    else:
        print("无不一致。")


async def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    target = date.fromisoformat(args.date) if args.date else None
    async with session_scope() as session:
        dates, pool_rows, bars_by_code, market_dates = await _load(session, target, args.days)
    await dispose_engine()

    if not dates or not pool_rows:
        print(f"没有可对拍的数据：dates={[d.isoformat() for d in dates]} rows={len(pool_rows)}")
        return 1

    report = _audit(dates, pool_rows, bars_by_code, market_dates, args.limit)
    _print_report(report)
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nJSON 已写入 {args.json}")
    if args.fail_on_mismatch and report["total_mismatched"]:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
