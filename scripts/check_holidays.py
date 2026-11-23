"""休市表（`backend/app/marketdata/infrastructure/holidays.json`）维护门闸。

为什么要有这道门：交易日判错不会报错，只会**静默地**把休市日当交易日——
采集空转、事件按错日期落库、下单时间窗算错。休市表是唯一能回答「今天开不开市」的
离线判据，它一旦漏年份或写错格式，全系统都跟着错。

校验三件事：
1. 结构：年份键四位数字、日期 `YYYY-MM-DD` 且年份与键一致、无重复、无周末；
2. 覆盖：**当年 + 下一年**都在表里（国务院一般 11 月发布次年安排）；
3. 预估：当年还在用预估表 = error（必须按公告核对），下一年是预估 = warning。

用法（CI 从 backend/ 目录跑）：

    python ../scripts/check_holidays.py

退出码：有 error 即 1；`--warn-only` 只打印不失败。
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.marketdata.domain.trading_days import (
    ESTIMATED_YEARS,
    HOLIDAY_YEARS,
    holiday_issues,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="休市表校验")
    parser.add_argument(
        "--today", help="按指定日期判断覆盖范围（YYYY-MM-DD，默认系统今天）"
    )
    parser.add_argument("--warn-only", action="store_true", help="只打印不失败")
    args = parser.parse_args(argv)

    today = date.fromisoformat(args.today) if args.today else date.today()
    estimated = ", ".join(str(year) for year in sorted(ESTIMATED_YEARS)) or "无"
    print(f"休市表年份：{', '.join(str(year) for year in HOLIDAY_YEARS)}（预估：{estimated}）")

    errors, warnings = holiday_issues(today)
    for message in warnings:
        print(f"WARN  {message}")
    for message in errors:
        print(f"ERROR {message}")

    if errors and not args.warn_only:
        print(f"休市表校验未通过：{len(errors)} error / {len(warnings)} warning")
        return 1
    print(f"休市表校验通过：{len(errors)} error / {len(warnings)} warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
