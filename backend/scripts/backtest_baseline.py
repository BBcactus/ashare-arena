"""回测基线：用已在采的全量日线回放「站上 MA20 + 放量」（**只读，不写库**）。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.backtest_baseline                    # 最近 20 个交易日
    .venv/Scripts/python.exe -m scripts.backtest_baseline --days 20 --show-snapshot
    .venv/Scripts/python.exe -m scripts.backtest_baseline --start 2026-10-08 --end 2026-11-24
    .venv/Scripts/python.exe -m scripts.backtest_baseline --json /tmp/bt.json

口径（详见 `docs/backtest-baseline.md`）：
- 决策时点 = T 日收盘（只用 ≤ T 的日线 + T 日 15:05 后的涨停池 + 收盘后情绪/板块数据）；
- 成交 = T+1 开盘买入、T+2 开盘卖出（**T+1 一字涨停买不进，记为跳过**）；
- 单日等权最多持有 `--top-n` 只，组合日收益 = 当日各笔等权平均，净值逐日复利；
- 费用按 `app.shared.kernel.trading_rules.calc_fee`（佣金万 2.5 最低 5 元 + 卖出印花税 0.05% + 过户费），每笔名义本金 `--notional`。

退出码：0 = 跑通；1 = 读取/参数失败。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.shared.infra.calendar import NoTradingDayError
from app.shared.infra.db import dispose_engine, session_scope
from app.strategy.application.backtest import (
    DEFAULT_HISTORY,
    DEFAULT_NOTIONAL,
    MarketReplay,
    replay_strategy,
)
from app.strategy.domain.backtest import (
    BacktestReport,
    Ma20VolumeBreakout,
    Strategy,
)

DEFAULT_DAYS = 20

#: 策略注册表：名字 → 工厂（接受 `top_n` 的策略自己收，别的策略可以只收无参）。
#: 新增策略：实现 `Strategy` 协议后在这里登记一条，`--strategy` 就多一个选项。
STRATEGIES: dict[str, Callable[..., Strategy]] = {
    "ma20_volume_breakout": Ma20VolumeBreakout,
}


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="回测基线（只读）")
    parser.add_argument("--strategy", default="ma20_volume_breakout", choices=sorted(STRATEGIES))
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help="最近 N 个交易日（默认 20）")
    parser.add_argument("--start", default=None, help="起始交易日 YYYY-MM-DD（配 --end）")
    parser.add_argument("--end", default=None, help="结束交易日 YYYY-MM-DD（配 --start）")
    parser.add_argument("--top-n", type=int, default=5, help="单日最多持有只数（默认 5）")
    parser.add_argument("--history", type=int, default=DEFAULT_HISTORY, help="每票回看日线根数")
    parser.add_argument("--notional", default=str(DEFAULT_NOTIONAL), help="每笔名义本金（元）")
    parser.add_argument("--trades", type=int, default=20, help="逐笔明细打印条数（0 = 不打印）")
    parser.add_argument("--show-snapshot", action="store_true", help="打印最后一日快照摘要")
    parser.add_argument("--json", default=None, help="把完整结果写到这个 JSON 文件")
    return parser.parse_args(argv)


def _window(calendar_days: list[date], args: argparse.Namespace) -> list[date]:
    if (args.start is None) != (args.end is None):
        raise NoTradingDayError("--start 与 --end 必须同时给")
    if args.start and args.end:
        start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
        if start > end:
            raise NoTradingDayError(f"--start {start} 晚于 --end {end}")
        return [day for day in calendar_days if start <= day <= end]
    if args.days <= 0:
        raise NoTradingDayError("--days 必须为正")
    return calendar_days[-args.days :]


def _print_report(report: BacktestReport, args: argparse.Namespace) -> None:
    summary = report.summary()
    print(f"策略: {report.strategy}  参数: {report.params}")
    print(f"窗口: {report.start} .. {report.end}（{summary['trading_days']} 个有成交的交易日）")
    print()
    print(f"  笔数         {report.count}")
    print(f"  胜率         {report.win_rate * 100:.2f}%")
    print(f"  平均收益     {report.avg_return * 100:+.3f}%")
    print(f"  收益中位数   {report.median_return * 100:+.3f}%")
    print(f"  累计收益     {report.cumulative_return * 100:+.3f}%（逐日复利）")
    print(f"  最大回撤     {report.drawdown * 100:.3f}%")
    print(
        f"  等权基准     {report.benchmark_cumulative_return * 100:+.3f}%"
        f"（日均 {summary['benchmark_avg_return'] * 100:+.3f}%）"
    )
    print(f"  日均超额     {summary['excess_avg_return'] * 100:+.3f}%")
    if report.skips:
        print()
        print("跳过（信号被过滤，不计入统计）:")
        for reason, count in sorted(report.skips.items(), key=lambda item: -item[1]):
            print(f"  {count:4d}  {reason}")
    if report.gaps:
        print()
        print("数据缺口（不当 0）:")
        for gap in report.gaps:
            print(f"  - {gap}")
    if args.trades and report.trades:
        print()
        print(f"逐笔明细（前 {min(args.trades, report.count)} 笔）:")
        print("  信号日      代码      名称        买入日      买价    卖出日      卖价    净收益")
        for trade in report.trades[: args.trades]:
            print(
                f"  {trade.signal_date}  {trade.code}  {trade.name[:6]:<8}"
                f"  {trade.entry_date}  {trade.entry_price:>7}"
                f"  {trade.exit_date}  {trade.exit_price:>7}  {trade.net_return * 100:+6.2f}%"
            )


def _payload(report: BacktestReport, snapshots: dict) -> dict:
    return {
        "summary": report.summary(),
        "trades": [
            {
                "signal_date": trade.signal_date.isoformat(),
                "code": trade.code,
                "name": trade.name,
                "score": round(trade.score, 4),
                "entry_date": trade.entry_date.isoformat(),
                "entry_price": str(trade.entry_price),
                "exit_date": trade.exit_date.isoformat(),
                "exit_price": str(trade.exit_price),
                "gross_return": round(trade.gross_return, 6),
                "net_return": round(trade.net_return, 6),
                "fee": str(trade.fee),
                "reason": trade.reason,
            }
            for trade in report.trades
        ],
        "daily_returns": [[day.isoformat(), round(ret, 6)] for day, ret in report.daily_returns],
        "benchmark_returns": [
            [day.isoformat(), round(ret, 6)] for day, ret in report.benchmark_returns
        ],
        "snapshots": [snapshot.summary() for snapshot in snapshots.values()],
    }


async def _run(args: argparse.Namespace) -> int:
    notional = Decimal(args.notional)
    try:
        async with session_scope() as session:
            replay = MarketReplay(session, history=args.history)
            calendar = await replay.calendar()
            days = _window(list(calendar.days), args)
            if not days:
                print("窗口内没有交易日", file=sys.stderr)
                return 1
            data = await replay.load(days)
            report = replay_strategy(
                data, STRATEGIES[args.strategy](top_n=args.top_n), notional=notional
            )
            payload = _payload(report, data.snapshots)
    finally:
        await dispose_engine()

    _print_report(report, args)
    if args.show_snapshot:
        print()
        print("最后一日快照:")
        print(json.dumps(payload["snapshots"][-1], ensure_ascii=False, indent=2))
    if args.json:
        path = Path(args.json)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n完整结果已写入 {path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except (NoTradingDayError, ValueError) as exc:
        print(f"回测失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
