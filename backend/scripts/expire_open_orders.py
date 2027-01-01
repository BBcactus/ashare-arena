"""日终废单手动入口：把到期的未成交委托置为 `expired` 并释放冻结。

正常由调度器每交易日 15:05 自动跑（`order-expiry`）；这个脚本用于
「进程当时没起、事后补作废」或本地调试。

用法（backend/ 下）：
    .venv/Scripts/python.exe scripts/expire_open_orders.py            # 到期即废
    .venv/Scripts/python.exe scripts/expire_open_orders.py --dry-run  # 只看会废哪些
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.config import get_settings
from app.shared.kernel.time import now_cn
from app.trading.application.orders import expire_open_orders, is_expiry_due
from app.trading.infrastructure.sql_repository import trading_repo_scope


async def main(dry_run: bool) -> int:
    settings = get_settings()
    now = now_cn()
    async with trading_repo_scope() as repo:
        if dry_run:
            orders = await repo.list_open_orders(limit=500)
            due = [
                {"id": o.id, "code": o.code, "side": str(o.side),
                 "remaining_qty": o.remaining_qty, "submitted_at": str(o.submitted_at)}
                for o in orders
                if is_expiry_due(o, now)
            ]
            print(json.dumps({"due": len(due), "orders": due}, ensure_ascii=False))
            return 0
        result = await expire_open_orders(repo, settings, now=now)
        print(json.dumps(result.to_dict(), ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="只列即将作废的委托")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.dry_run)))
