"""真库回归（P0-1）：满仓买单部分成交时 `frozen_cash > cash` 是合法中间态。

修复前 `20261297_trading_checks` 的 `ck_capital_account_frozen_within_cash` 与
`ck_capital_account_withdrawable_cash_non_negative` 会拦下这条真实账务路径：
买单冻结按 `est_fee = calc_fee(限价×qty)`，成交时 `fee_delta` 在首笔成交一次性
计入最低佣金 5 元，而解冻按 `est_fee` 等比份额 —— 当可用资金已被这笔委托吃光
（`available_cash == 0`，例如 `cash=3005.03, qty=300 @10.00, est_fee=5.03`），
部分成交 100 股后 `cash=2000.02`、`frozen_cash=2003.35`、
`withdrawable_cash=-3.33`，`_apply` 的 commit 撞 CHECK → 撮合每轮整笔回滚、
订单永久 `submitted`。

本用例跑真实 `place_order` → `OrderMatcher._apply`，两种 mandate 各一例：

- `full_position`：`MandateLimits(max_position_pct=1.0)`（评审原始复现）；
- `default_mandate`：默认 `max_position_pct=0.20`（另持 80% 仓位把现金吃满）。

断言：`_apply` 不抛、成交/订单/账务落库且三态自洽、`reconcile_trading_invariants`
12 条查询都不把该合法态报成违例（`withdrawable_vs_cash` 只校验派生列口径）。
"""
from __future__ import annotations

import uuid
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import text

from app.core.config import Settings
from app.shared.infra.db import session_scope
from app.trading.application.matching import OrderMatcher
from app.trading.application.orders import PlaceOrderCommand, place_order
from app.trading.domain.account_rules import AccountRules
from app.trading.domain.mandate import MandateLimits
from app.trading.domain.models import (
    Account,
    BookLevel,
    BookView,
    MatchSummary,
    Position,
    QuoteView,
)
from app.trading.infrastructure.sql_repository import (
    SqlTradingRepository,
    trading_repo_scope,
)
from scripts.reconcile_trading_invariants import run_reconciliation
from tests.test_trading_order_atomicity_db import (
    CODE,
    NOW,
    TODAY,
    _cleanup,
    _seed_security,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

CASH = Decimal("3005.03")
QTY = 300
PRICE = Decimal("10.00")
CODE_OTHER = "600001"


def _quote() -> QuoteView:
    return QuoteView(
        code=CODE,
        name="浦发银行",
        price=PRICE,
        prev_close=Decimal("10.00"),
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
        as_of=NOW,
        ingested_at=NOW,
        trade_date=TODAY,
    )


def _book(*, ask_qty: int = 100) -> BookView:
    return BookView(
        code=CODE,
        bids=(BookLevel(Decimal("9.99"), 500),),
        asks=(BookLevel(PRICE, ask_qty),),
        ts=NOW,
        ingested_at=NOW,
        trade_date=TODAY,
        source="test",
    )


class _Market:
    def __init__(self, quote: QuoteView, book: BookView) -> None:
        self._quote = quote
        self._book = book

    async def quote(self, code: str) -> QuoteView:
        return self._quote

    async def quotes(self, codes: list[str]) -> dict[str, QuoteView]:
        return {code: self._quote for code in codes}

    async def book(self, code: str) -> BookView:
        return self._book


async def _seed_account(
    principal_id: UUID, *, rules: AccountRules
) -> UUID:
    async with session_scope() as session:
        account = await SqlTradingRepository(session).add_account(
            Account(
                id=None,
                principal_id=principal_id,
                initial_capital=CASH,
                cash=CASH,
                withdrawable_cash=CASH,
                rules=rules,
            )
        )
        assert account.id is not None
        return account.id


async def _seed_position(
    account_id: UUID, *, code: str, qty: int, last_price: str
) -> None:
    async with session_scope() as session:
        await SqlTradingRepository(session).save_position(
            Position(
                account_id=account_id,
                code=code,
                qty_total=qty,
                qty_available=qty,
                last_price=Decimal(last_price),
            )
        )


@pytest.mark.parametrize(
    "mandate_kind",
    ["full_position", "default_mandate"],
)
async def test_fully_invested_buy_partial_fill_persists_and_reconciles(
    mandate_kind: str,
) -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    if mandate_kind == "full_position":
        rules = AccountRules(
            mandate=MandateLimits(max_position_pct=Decimal("1.0"))
        )
    else:
        # 默认 mandate（单票 20% / 总仓 100%）：另持 12020 元仓位，现金 3005.03
        # 恰好是权益 15025.03 的 20% 以内 → 本单 3000 元能花光现金。
        rules = AccountRules.default()
    account_id = await _seed_account(principal_id, rules=rules)
    try:
        if mandate_kind == "default_mandate":
            await _seed_position(
                account_id, code=CODE_OTHER, qty=1000, last_price="12.02"
            )

        settings = Settings(
            dev_principal_id=principal_id,
            matcher_force_session=True,
            protection_enabled=False,
        )
        quote = _quote()
        book = _book(ask_qty=100)
        market = _Market(quote, book)

        async with trading_repo_scope() as repo:
            result = await place_order(
                repo,
                market,
                settings,
                PlaceOrderCommand(
                    code=CODE,
                    side="buy",
                    price=PRICE,
                    qty=QTY,
                    reason="满仓部分成交回归",
                ),
                principal_id=principal_id,
                now=NOW,
            )
        order_id = int(result.fact["id"])
        assert result.fact["status"] == "submitted"

        async with session_scope() as session:
            account_before = await SqlTradingRepository(session).get_account(account_id)
        assert account_before is not None
        assert account_before.cash == CASH
        assert account_before.frozen_cash == CASH
        assert account_before.withdrawable_cash == Decimal("0.00")

        async with session_scope() as session:
            order = await SqlTradingRepository(session).get_order(order_id)
        assert order is not None

        matcher = OrderMatcher(
            repo_scope=trading_repo_scope,
            market=market,
            settings=settings,
            task_enabled=False,
        )
        # 修复前这里抛 IntegrityError（ck_capital_account_frozen_within_cash），
        # 事务回滚后订单停留在 submitted、0 成交。
        await matcher._apply(
            order=order,
            quote=quote,
            book=book,
            now=NOW,
            summary=MatchSummary(),
        )

        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            fresh_order = await repo.get_order(order_id)
            account = await repo.get_account(account_id)
            assert fresh_order is not None and account is not None
            assert fresh_order.status.value == "partial"
            assert fresh_order.filled_qty == 100
            assert fresh_order.filled_amount == Decimal("1000.00")
            trades = (
                await session.execute(
                    text(
                        "select qty, amount, fee from oms_trade"
                        " where account_id = :aid order by id"
                    ),
                    {"aid": account_id},
                )
            ).all()
            assert [(int(r.qty), r.amount, r.fee) for r in trades] == [
                (100, Decimal("1000.00"), Decimal("5.01"))
            ]
            # 满分资金 + 首笔最低佣金 5 元一次性收取 vs est_fee 等比解冻：
            # 2000.02 / 2003.35 / -3.33 是合法中间态，不再被 CHECK 拒绝。
            assert account.cash == Decimal("2000.02")
            assert account.frozen_cash == Decimal("2003.35")
            assert account.withdrawable_cash == Decimal("-3.33")
            assert account.frozen_cash > account.cash
            assert account.withdrawable_cash == (
                account.cash - account.frozen_cash
            )
            # 冻结仍等于 `buy_frozen_remaining` 口径（在途买单剩余冻结）
            assert fresh_order.frozen_remaining() == account.frozen_cash

            findings = await run_reconciliation(session)
            # 只按结构化字段判定归属：`str(order_id) in str(finding)` 会拿
            # 「10」去命中别的账户的 initial_capital「1000000.00」或「0.00」，
            # 把全量套件里无关账户的既有对账发现误判成本用例的问题。
            def _is_related(finding: dict) -> bool:
                row = finding.get("row") or {}
                return (
                    row.get("account_id") == str(account_id)
                    or row.get("order_id") == str(order_id)
                    or row.get("id") == str(order_id)
                )

            related = [finding for finding in findings if _is_related(finding)]
            assert related == [], f"合法中间态被对账误报：{related}"
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)
