"""Orca 跟踪项 107（真库红→绿）：真实终态路径必须让委托退出竞价池。

不变式：`auction_pending=true ⇒ status 在途（submitted / partial）`。基线
（`72201e22`）实测：09:16 竞价窗口挂单（`auction_pending=true`）分别走真实撤单
（`cancel_order`）、日终废单（`expire_open_orders`）、账户收口撤单
（`LiquidateAccountAtMarket`）后，库里的 `auction_pending` 仍为 true——撤单回执
`status=cancelled` 与 `auction_pending=true` 自相矛盾，部分索引
`ix_oms_order_auction_pending` 持续收终态行。修复（`Order.enter_terminal`）后
三条路径都要清零，且**在途**竞价单的标记一个都不能被误清（09:25 结算还靠它）。

**必须真库**：复现的是 `save_order` 原样回写 + `get_order_for_update` 身份映射下的
行级事实，假仓储看不到；行情用假桩（价格完全可控）。本文件不做「DB 不可达则
skip」探测，连不上测试库直接失败；本地用 `ARENA_TEST_DATABASE_URL` 指向临时库
（`alembic upgrade head` 后跑）。

含一条回填迁移用例（`20261287_auction_pending_fix`）：在真库同一事务里造污染行
→ 跑迁移回填函数 → 断言只清终态行、重复执行 0 行 → 事务整体 rollback，不留脏行。
"""
from __future__ import annotations

import importlib.util
import pathlib
import uuid
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.marketdata.infrastructure.models import Security as SecurityRow
from app.shared.infra.db import session_scope
from app.shared.kernel.time import CN_TZ
from app.trading.application.liquidation import LiquidateAccountAtMarket
from app.trading.application.orders import (
    PlaceOrderCommand,
    cancel_order,
    expire_open_orders,
    place_order,
)
from app.trading.domain.models import Account
from app.trading.infrastructure.models import OmsOrder
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_flow import FakeMarket, _book, _quote, _settings

pytestmark = pytest.mark.asyncio(loop_scope="session")

CODE = "600000"
#: 竞价窗口内（09:15–09:20 可挂可撤）；废单在收盘后。2026-11-19 周四，非节假日。
PLACE_NOW = datetime(2026, 11, 19, 9, 16, tzinfo=CN_TZ)
CANCEL_NOW = datetime(2026, 11, 19, 9, 18, tzinfo=CN_TZ)
CLOSE_NOW = datetime(2026, 11, 19, 15, 30, tzinfo=CN_TZ)

MIGRATION = (
    pathlib.Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "20261287_auction_pending_fix.py"
)


# ---------------------------------------------------------------- 种子 / 清理


async def _seed_security(code: str = CODE) -> bool:
    """确保 `securities` 有该代码；返回是否是本用例插入的（清理时只删自己插的）。"""
    async with session_scope() as session:
        exists = (
            await session.execute(
                text("select 1 from securities where code = :code"), {"code": code}
            )
        ).scalar_one_or_none()
        if exists:
            return False
        session.add(SecurityRow(code=code, name="浦发银行", market="SH", board="main"))
    return True


async def _seed_account(principal_id: UUID, *, cash: str = "100000.00") -> UUID:
    async with session_scope() as session:
        account = await SqlTradingRepository(session).add_account(
            Account(
                id=None,
                principal_id=principal_id,
                initial_capital=Decimal(cash),
                cash=Decimal(cash),
                withdrawable_cash=Decimal(cash),
            )
        )
        assert account.id is not None
        return account.id


async def _cleanup(
    account_id: UUID, principal_id: UUID, *, security_inserted: bool
) -> None:
    async with session_scope() as session:
        for table in (
            "oms_trade",
            "oms_ledger",
            "oms_order_trigger",
            "oms_order",
            "oms_position",
            "oms_roll",
            "risk_breaker",
        ):
            await session.execute(
                text(f"delete from {table} where account_id = :aid"), {"aid": account_id}
            )
        await session.execute(
            text(
                "delete from capital_transfer"
                " where account_id = :aid or principal_id = :pid"
            ),
            {"aid": account_id, "pid": principal_id},
        )
        await session.execute(
            text("delete from user_capital where principal_id = :pid"),
            {"pid": principal_id},
        )
        await session.execute(
            text("delete from audit_log where actor_id = :pid"),
            {"pid": str(principal_id)},
        )
        await session.execute(
            text("delete from event where payload->>'account_id' = :sid"),
            {"sid": str(account_id)},
        )
        await session.execute(
            text("delete from capital_account where id = :aid"), {"aid": account_id}
        )
        if security_inserted:
            await session.execute(
                text("delete from securities where code = :code"), {"code": CODE}
            )


class _NoQuoteMarket:
    """收口用例账户无持仓，`quotes` 不会被调用。"""

    async def quotes(self, codes):
        return {}


async def _place_in_opening_auction(principal_id: UUID) -> dict:
    """09:16 竞价窗口挂一张买单：`auction_pending=true`，等 09:25 结算。"""
    async with session_scope() as session:
        result = await place_order(
            SqlTradingRepository(session),
            FakeMarket(replace(_quote(), as_of=PLACE_NOW), _book()),
            _settings(),
            PlaceOrderCommand(code=CODE, side="buy", price=Decimal("10.00"), qty=100),
            principal_id=principal_id,
            now=PLACE_NOW,
        )
    assert result.ok, result
    assert result.fact["auction_pending"] is True, "09:16 的委托必须进竞价池（R1）"
    return result.fact


async def _order_flags(order_id: int) -> tuple[str, bool]:
    async with session_scope() as session:
        row = await session.get(OmsOrder, order_id)
        assert row is not None
        return row.status, bool(row.auction_pending)


# ------------------------------------------------------------------- 红→绿


async def test_cancel_in_auction_window_clears_auction_pending() -> None:
    """撤单终态：库里标记清零，回执不再「status=cancelled 却 auction_pending=true」。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        placed = await _place_in_opening_auction(principal_id)
        order_id = placed["id"]
        assert await _order_flags(order_id) == ("submitted", True)

        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            # 在途 + pending 是竞价池的合法输入：撤单前必须查得到（真实链路不误清）
            pending = await repo.list_auction_pending_orders(
                since=PLACE_NOW, before=CANCEL_NOW
            )
            assert order_id in {order.id for order in pending}

            result = await cancel_order(
                repo, _settings(), order_id, principal_id=principal_id, now=CANCEL_NOW
            )

        assert result.ok, result
        assert result.fact["status"] == "cancelled"
        assert result.fact["auction_pending"] is False, (
            "撤单回执自相矛盾：status=cancelled 却 auction_pending=true（Orca 跟踪项 107）"
        )
        assert await _order_flags(order_id) == ("cancelled", False)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_day_end_expire_clears_auction_pending() -> None:
    """日终废单：撮合进程全天停摆时，竞价单会带着 true 走到 expired——必须清掉。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        placed = await _place_in_opening_auction(principal_id)
        order_id = placed["id"]

        async with session_scope() as session:
            result = await expire_open_orders(
                SqlTradingRepository(session), _settings(), now=CLOSE_NOW
            )
        assert result.ok, result

        assert await _order_flags(order_id) == ("expired", False)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_liquidation_cancel_clears_auction_pending() -> None:
    """账户收口撤在途委托：退赛账户的竞价单同样是终态，标记不得残留。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        placed = await _place_in_opening_auction(principal_id)
        order_id = placed["id"]

        async with session_scope() as session:
            outcome = await LiquidateAccountAtMarket(
                SqlTradingRepository(session), _NoQuoteMarket(), note="退赛"
            ).execute(account_id=account_id, now=CLOSE_NOW)

        assert outcome is not None and outcome.cancelled_orders == 1
        assert await _order_flags(order_id) == ("cancelled", False)
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


# ------------------------------------------------------- 迁移回填（存量清理）


def _load_migration():
    spec = importlib.util.spec_from_file_location(
        "_auction_pending_terminal", MIGRATION
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_backfill_clears_terminal_rows_only_and_is_idempotent() -> None:
    """回填口径：终态 + true 清零；在途 + true 一行不碰；重复执行 0 行。"""
    module = _load_migration()
    rows = {
        # key: (status, auction_pending, 期望回填后的 flag)
        "cancelled": ("cancelled", True, False),
        "expired": ("expired", True, False),
        "filled": ("filled", True, False),
        "submitted": ("submitted", True, True),
        "partial": ("partial", True, True),
        "clean_terminal": ("cancelled", False, False),
    }
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            trans = await conn.begin()
            try:
                account_id = (
                    await conn.execute(
                        text(
                            "insert into capital_account (principal_id, name, cash)"
                            " values (:pid, :name, 100000.00) returning id"
                        ),
                        {"pid": uuid.uuid4(), "name": f"fix107-mig-{uuid.uuid4().hex[:8]}"},
                    )
                ).scalar_one()
                ids: dict[str, int] = {}
                for key, (status, flag, _) in rows.items():
                    ids[key] = (
                        await conn.execute(
                            text(
                                "insert into oms_order (account_id, code, side, price,"
                                " qty, status, submitted_at, auction_pending)"
                                " values (:aid, :code, 'buy', 10.00, 100, :status,"
                                "         :ts, :pend) returning id"
                            ),
                            {
                                "aid": account_id,
                                "code": CODE,
                                "status": status,
                                "ts": PLACE_NOW,
                                "pend": flag,
                            },
                        )
                    ).scalar_one()

                updated = await conn.run_sync(module.backfill_terminal_auction_pending)
                assert updated == 3, f"只应清三张终态污染行，实际 {updated}"
                flags = dict(
                    (
                        await conn.execute(
                            text(
                                "select id, auction_pending from oms_order"
                                " where id = any(:ids)"
                            ),
                            {"ids": list(ids.values())},
                        )
                    ).all()
                )
                for key, (_, _, expected) in rows.items():
                    assert flags[ids[key]] is expected, f"{key} 行的回填结果不对"

                assert (
                    await conn.run_sync(module.backfill_terminal_auction_pending) == 0
                ), "重复执行必须 0 行（幂等）"
            finally:
                await trans.rollback()
    finally:
        await engine.dispose()
