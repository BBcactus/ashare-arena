"""交易链路冒烟：真实 PG + 假行情，验证 下单→撮合→账务 全链路与对账不变量。

用法（backend/ 下）：

    .venv/Scripts/python.exe scripts/dev_smoke_trading.py              # 默认 --dry-run：只读校验 + 打印计划
    .venv/Scripts/python.exe scripts/dev_smoke_trading.py --execute    # 真实执行（写库/下单/撮合/T+1）

守卫（2026-11-23 事故后加）：2026-11-23 10:30:59 本脚本发过一条真实 event 4751，
唤醒了 agent 3/4。所以真实执行默认**拒绝在交易时段跑**，必须显式 `--allow-during-session`
才越过，并打印醒目警告。交易日判定走离线休市表（`is_trading_day`），不看当日日线。

脚本自建 冒烟专用 UUID 的临时账户，跑完删掉，不动 dev 账户。
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import delete, func, select

from app.core.config import get_settings
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.infra.db import session_scope
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side, calc_fee
from app.trading.application.matching import OrderMatcher, roll_t1
from app.trading.application.orders import PlaceOrderCommand, place_order
from app.trading.application.portfolio import get_account, list_positions
from app.trading.domain.models import Account, BookLevel, BookView, QuoteView
from app.trading.infrastructure.models import (
    CapitalAccount,
    OmsLedger,
    OmsOrder,
    OmsPosition,
    OmsRoll,
    OmsTrade,
)
from app.trading.infrastructure.sql_repository import trading_repo_scope

PRINCIPAL = UUID("4de1e836-1aae-4da1-be52-a07295a1b1ab")
CODE = "600000"

#: 交易时段：集合竞价 09:15 开始，收盘集合竞价 15:00 结束。
#: **午休 11:30–13:00 不单独放行**——午休跑出来的委托会在 13:00 开盘立刻成交，
#: 与盘中跑没有区别；把它排除只会给「午休偷跑」留一个口子。所以守卫是一个连续区间，
#: 左闭右开：`09:15:00` 起拦，`15:00:00` 起放行（15:00 之后不会再有成交）。
SESSION_START = time(9, 15)
SESSION_END = time(15, 0)


@dataclass(frozen=True, slots=True)
class SessionGuard:
    """交易时段守卫的判定结果（纯数据，供脚本与测试共用）。"""

    allowed: bool
    reason: str
    warning: str | None = None


def session_guard(
    now: datetime, *, is_trading_day: bool, allow_during_session: bool = False
) -> SessionGuard:
    """判断此刻能不能真实执行冒烟。

    - 非交易日：放行（没有盘中撮合，写库不会撞上正在跑的 agent）；
    - 交易时段 `[09:15, 15:00)`：默认拒绝，`allow_during_session=True` 时放行并给警告；
    - 其余时刻（盘前 / 盘后）：放行。
    """
    moment = now.astimezone(CN_TZ)
    clock = moment.timetz().replace(tzinfo=None)
    if not is_trading_day:
        return SessionGuard(True, f"{moment:%Y-%m-%d} 非交易日，无盘中撮合")
    in_session = SESSION_START <= clock < SESSION_END
    if not in_session:
        return SessionGuard(
            True,
            f"{clock:%H:%M:%S} 不在交易时段 "
            f"{SESSION_START:%H:%M}–{SESSION_END:%H:%M}",
        )
    if allow_during_session:
        return SessionGuard(
            True,
            f"{clock:%H:%M:%S} 在交易时段，已由 --allow-during-session 放行",
            warning=(
                "⚠️  正在交易时段真实执行：会写库（冒烟专用账户）、下单、撮合，"
                "并可能发出真实事件唤醒正在跑的 agent。"
            ),
        )
    return SessionGuard(
        False,
        f"{clock:%H:%M:%S} 在交易时段 "
        f"{SESSION_START:%H:%M}–{SESSION_END:%H:%M}，真实执行已拒绝",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="交易链路冒烟（默认 --dry-run，只读校验 + 打印计划）",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="真实执行：写临时账户、下单、撮合、T+1、清理（默认只做 dry-run）",
    )
    parser.add_argument(
        "--allow-during-session",
        action="store_true",
        help=f"越过交易时段守卫（{SESSION_START:%H:%M}–{SESSION_END:%H:%M} 默认拒绝真实执行）",
    )
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    return build_parser().parse_args(argv)


class FakeMarket:
    """开盘状态：卖一 10.00 × 600，卖二 10.01 × 600。"""

    def __init__(self, now: datetime) -> None:
        self._quote = QuoteView(
            code=CODE,
            name="浦发银行",
            price=Decimal("10.00"),
            prev_close=Decimal("10.00"),
            limit_up=Decimal("11.00"),
            limit_down=Decimal("9.00"),
            as_of=now,
            ingested_at=now,
            trade_date=now.date(),
        )
        self._book = BookView(
            code=CODE,
            bids=(BookLevel(Decimal("9.99"), 500),),
            asks=(BookLevel(Decimal("10.00"), 600), BookLevel(Decimal("10.01"), 600)),
            ts=now,
            ingested_at=now,
            trade_date=now.date(),
            source="smoke",
        )

    async def quote(self, code: str) -> QuoteView:
        return self._quote

    async def quotes(self, codes):
        return {c: self._quote for c in codes}

    async def book(self, code: str) -> BookView:
        return self._book


def _plan_lines(now: datetime) -> list[str]:
    return [
        f"1. 建临时账户 principal={PRINCIPAL}（初始资金 1,000,000.00）",
        f"2. 假行情下单：{CODE} 买入 {Decimal('10.01')} × 1000 股",
        "3. 跑一轮撮合（OrderMatcher.run_once），断言成交 2 笔 / 状态 filled",
        "4. 对账：资金 = 初始 - 成交额 - 费用；冻结归零；T+1 当日不可卖",
        f"5. T+1 roll：{now.date() + timedelta(days=1)} 09:20 后可卖",
        f"6. 清理 principal={PRINCIPAL} 的全部临时账户与子表数据",
    ]


async def dry_run(now: datetime) -> int:
    """只读预检：连库 + 看遗留数据 + 打印将要做什么，一行都不写。"""
    settings = get_settings()
    print("== dry-run（只读，不写库/不下单/不发事件） ==")
    print(f"时刻：{now.isoformat()}")
    print(f"dev_principal_id={settings.dev_principal_id}，code={CODE}")
    print("计划：")
    for line in _plan_lines(now):
        print(f"  {line}")
    try:
        async with session_scope() as session:
            await session.execute(select(1))
            existing = int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(CapitalAccount)
                        .where(CapitalAccount.principal_id == PRINCIPAL)
                    )
                ).scalar_one()
                or 0
            )
    except Exception as exc:  # noqa: BLE001 - 预检失败就是失败，原样告诉人
        print(f"预检失败：连不上数据库（{type(exc).__name__}: {exc}）")
        return 1
    if existing:
        print(
            f"注意：principal={PRINCIPAL} 已有 {existing} 个资金账户，"
            "上次可能中断未清理；真实执行会先建新账户，结束按 principal 一并清掉。"
        )
    else:
        print(f"预检通过：principal={PRINCIPAL} 无遗留账户。")
    print("dry-run 结束：未写入任何数据。加 --execute 才真实执行。")
    return 0


async def execute(now: datetime) -> int:
    settings = get_settings().model_copy(
        update={"dev_principal_id": PRINCIPAL, "matcher_force_session": True}
    )
    market = FakeMarket(now)

    async with trading_repo_scope() as repo:
        await repo.add_account(
            Account(
                id=None,
                principal_id=PRINCIPAL,
                initial_capital=Decimal("1000000.00"),
                cash=Decimal("1000000.00"),
                withdrawable_cash=Decimal("1000000.00"),
                source="personal",
            )
        )
        await repo.commit()

    async with trading_repo_scope() as repo:
        account = await repo.get_account_by_principal(PRINCIPAL)
        assert account is not None
        result = await place_order(
            repo,
            market,
            settings,
            PlaceOrderCommand(code=CODE, side="buy", price=Decimal("10.01"), qty=1000),
            now=now,
        )
        print("下单:", result.fact["status"], "冻结", result.fact["frozen_remaining"])

    matcher = OrderMatcher(trading_repo_scope, market, settings)
    summary = await matcher.run_once(now=now)
    print(
        "撮合:",
        {
            "scanned": summary.scanned,
            "trades": summary.filled_trades,
            "orders": summary.filled_orders,
        },
    )

    async with trading_repo_scope() as repo:
        account = await repo.get_account_by_principal(PRINCIPAL)
        assert account is not None
        positions = await repo.list_positions(account.id)
        orders = await repo.list_orders(account.id)
        trades = await repo.list_trades(account.id)
        ledger = await repo.list_ledger(account.id)
        order = orders[0]
        pos = positions[0]

        gross = sum(t.amount for t in trades)
        fee_total = sum(t.fee.total for t in trades)
        expect_cash = account.initial_capital - gross - fee_total
        expect_fee = calc_fee(Side.BUY, gross)
        print("委托:", order.status.value, "成交", order.filled_qty, "均价", order.avg_fill_price)
        print("持仓:", pos.qty_total, "可用", pos.qty_available, "成本", pos.cost_price)
        print(
            "成交笔数:",
            len(trades),
            "费用合计:",
            fee_total,
            "（按累计额重算:",
            expect_fee.total,
            "）",
        )
        print("账本条目:", len(ledger))
        print(
            "资金: cash",
            account.cash,
            "frozen",
            account.frozen_cash,
            "可用",
            account.available_cash,
        )

        assert order.status.value == "filled", order.status
        assert order.filled_qty == 1000
        assert pos.qty_total == 1000 and pos.qty_available == 0, "T+1 当天不可卖"
        assert account.cash == expect_cash, (account.cash, expect_cash)
        assert account.frozen_cash == 0
        assert fee_total == expect_fee.total, (fee_total, expect_fee.total)
        assert len(ledger) == 2 * len(trades)
        assert len(trades) == 2, "两档各一笔"

        account_view = await get_account(repo, market, settings)
        pos_view = await list_positions(repo, market, settings)
        print(
            "账户视图: equity",
            account_view.fact["equity"],
            "浮盈",
            account_view.fact["total_pnl"],
        )
        print("持仓视图:", pos_view.fact[0]["pnl"])

        next_morning = datetime.combine(now.date() + timedelta(days=1), time(9, 20), CN_TZ)
        rolled = await roll_t1(repo, calendar=None, now=next_morning, force_session=True)
        print("T+1 roll:", rolled)
        positions = await repo.list_positions(account.id)
        assert positions[0].qty_available == 1000
        assert positions[0].sellable_qty == 1000

    # 清理临时账户（顺序：子表→父表）
    async with session_scope() as session:
        rows = await session.execute(
            CapitalAccount.__table__.select().where(CapitalAccount.principal_id == PRINCIPAL)
        )
        account_ids = [r.id for r in rows]
        # 同一 principal 可能因中断重跑留下多个账户，一并清掉
        for model in (OmsTrade, OmsLedger, OmsOrder, OmsPosition, OmsRoll):
            await session.execute(delete(model).where(model.account_id.in_(account_ids)))
        await session.execute(delete(CapitalAccount).where(CapitalAccount.id.in_(account_ids)))
    print("冒烟通过，临时账户已清理")
    return 0


def main(argv: Sequence[str] | None = None, *, now: datetime | None = None) -> int:
    args = parse_args(argv)
    moment = (now or datetime.now(CN_TZ)).replace(microsecond=0)
    guard = session_guard(
        moment,
        is_trading_day=is_trading_day(moment.astimezone(CN_TZ).date()),
        allow_during_session=args.allow_during_session,
    )
    mode = "execute" if args.execute else "dry-run"
    print(f"[{mode}] 交易时段守卫：{'放行' if guard.allowed else '拒绝'} —— {guard.reason}")
    if guard.warning:
        print(guard.warning)
    if not args.execute:
        if not guard.allowed:  # dry-run 只读，行情时段也安全，仅提示
            print("（dry-run 只读，不受守卫限制；真实执行需等盘后或加 --allow-during-session）")
        return asyncio.run(dry_run(moment))
    if not guard.allowed:
        print(
            "拒绝真实执行：交易时段跑冒烟会写库、下单并可能唤醒正在跑的 agent。\n"
            "确认要跑请加 --allow-during-session；常规做法是 15:00 收盘后再跑。"
        )
        return 2
    return asyncio.run(execute(moment))


if __name__ == "__main__":
    raise SystemExit(main())
