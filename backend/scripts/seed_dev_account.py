"""种子：给 dev principal 建一个模拟盘账户（幂等）。

用法（在 backend/ 下）：
    .venv/Scripts/python.exe scripts/seed_dev_account.py
    .venv/Scripts/python.exe scripts/seed_dev_account.py --principal 1 --capital 1000000
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.shared.infra.db import session_scope
from app.trading.domain.models import Account, money
from app.trading.infrastructure.sql_repository import SqlTradingRepository


async def seed(principal_id: int, capital: Decimal) -> None:
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        existing = await repo.get_account_by_principal(principal_id)
        if existing is not None:
            print(
                f"账户已存在：id={existing.id} principal={principal_id} "
                f"cash={existing.cash} frozen={existing.frozen_cash}"
            )
            return
        account = Account(
            id=None,
            principal_id=principal_id,
            initial_capital=money(capital),
            cash=money(capital),
            frozen_cash=Decimal("0.00"),
            withdrawable_cash=money(capital),
            source="personal",
        )
        await repo.add_account(account)
        print(
            f"已创建账户：id={account.id} principal={principal_id} cash={account.cash}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="创建 dev 模拟盘账户")
    parser.add_argument("--principal", type=int, default=1)
    parser.add_argument("--capital", type=str, default="1000000")
    args = parser.parse_args()
    asyncio.run(seed(args.principal, Decimal(args.capital)))


if __name__ == "__main__":
    main()
