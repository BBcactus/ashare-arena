"""交易对账查询（`scripts/reconcile_trading_invariants.py`）真库用例（数据一致性 P2-6）。

库内 CHECK 只能管单行，跨行不变量（冻结总额 vs 在途买单、持仓冻结 vs 在途卖单、
现金 vs 流水、最新流水余额 vs 现金、委托累计成交 vs 成交明细、可取现金口径）只能靠
只读对账查询。这里在真库上造两套探针账户：

- **干净账户**：一份手工对齐的账（期初 10 万、成交 1000/费用 5、挂单冻结 1005、
  持仓 200 冻 100）→ 五条跨行查询都不应命中它；
- **脏账户**：故意破坏每条跨行不变量（DB CHECK 仍全部满足，因为这些都是跨行/派生
  关系）→ 对应查询必须逐条报出。

用探针 id/code 过滤结果，不要求整库只有本用例的数据。
"""
from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.shared.infra.db import session_scope
from scripts.reconcile_trading_invariants import run_reconciliation

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

CROSS_ROW_QUERIES = {
    "cash_vs_ledger",
    "frozen_cash_vs_open_buy_orders",
    "position_frozen_vs_open_sell_orders",
    "latest_ledger_balance_vs_cash",
    "order_filled_vs_trades",
    "withdrawable_vs_cash",
}


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def require_db() -> AsyncIterator[None]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库就整组 skip（同其它真库用例）
        pytest.skip(f"对账查询真库用例需要 DATABASE_URL：{exc}")
    yield


async def _insert(sql: str, params: dict) -> object:
    async with session_scope() as session:
        return (await session.execute(text(sql), params)).scalar_one()


async def _seed_clean() -> dict:
    tag = uuid.uuid4().hex[:10]
    code = f"P{tag[:5]}"
    account_id = await _insert(
        "INSERT INTO capital_account "
        "(principal_id, name, initial_capital, cash, frozen_cash, withdrawable_cash) "
        "VALUES (:pid, :name, 100000.00, 99995.00, 1005.00, 98990.00) RETURNING id",
        {"pid": uuid.uuid4(), "name": f"recon-clean-{tag}"},
    )
    buy_order_id = await _insert(
        "INSERT INTO oms_order "
        "(account_id, code, side, price, qty, est_fee, status) "
        "VALUES (:aid, :code, 'buy', 10.00, 100, 5.00, 'submitted') RETURNING id",
        {"aid": account_id, "code": code},
    )
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO oms_position "
                "(account_id, code, qty_total, qty_available, frozen_qty, "
                " cost_price, last_price) "
                "VALUES (:aid, :code, 200, 200, 100, 10.0000, 10.000)"
            ),
            {"aid": account_id, "code": code},
        )
    sell_order_id = await _insert(
        "INSERT INTO oms_order "
        "(account_id, code, side, price, qty, status) "
        "VALUES (:aid, :code, 'sell', 10.00, 100, 'submitted') RETURNING id",
        {"aid": account_id, "code": code},
    )
    filled_order_id = await _insert(
        "INSERT INTO oms_order "
        "(account_id, code, side, price, qty, filled_qty, filled_amount, est_fee, status) "
        "VALUES (:aid, :code, 'buy', 10.00, 100, 100, 1000.00, 5.00, 'filled') "
        "RETURNING id",
        {"aid": account_id, "code": code},
    )
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO oms_trade "
                "(order_id, account_id, code, side, price, qty, amount, fee, "
                " commission, stamp_tax, transfer_fee, match_type) "
                "VALUES (:oid, :aid, :code, 'buy', 10.00, 100, 1000.00, 5.00, "
                " 5.00, 0.00, 0.00, 'continuous')"
            ),
            {"oid": filled_order_id, "aid": account_id, "code": code},
        )
        await session.execute(
            text(
                "INSERT INTO oms_ledger "
                "(account_id, trade_date, type, delta_cash, delta_qty, balance_after, "
                " ref_id, note) "
                "VALUES (:aid, current_date, 'fee', -5.00, 0, 99995.00, :oid, 'probe')"
            ),
            {"aid": account_id, "oid": filled_order_id},
        )
    return {
        "tag": tag,
        "code": code,
        "account_id": account_id,
        "order_ids": [buy_order_id, sell_order_id, filled_order_id],
    }


async def _seed_dirty() -> dict:
    tag = uuid.uuid4().hex[:10]
    code = f"D{tag[:5]}"
    account_id = await _insert(
        "INSERT INTO capital_account "
        "(principal_id, name, initial_capital, cash, frozen_cash, withdrawable_cash) "
        "VALUES (:pid, :name, 100000.00, 99000.00, 0.00, 12345.00) RETURNING id",
        {"pid": uuid.uuid4(), "name": f"recon-dirty-{tag}"},
    )
    # 在途买单冻结应为 1005，但 frozen_cash=0；在途卖单 100 股对应 frozen_qty=50。
    await _insert(
        "INSERT INTO oms_order "
        "(account_id, code, side, price, qty, est_fee, status) "
        "VALUES (:aid, :code, 'buy', 10.00, 100, 5.00, 'submitted') RETURNING id",
        {"aid": account_id, "code": code},
    )
    await _insert(
        "INSERT INTO oms_order "
        "(account_id, code, side, price, qty, status) "
        "VALUES (:aid, :code, 'sell', 10.00, 100, 'submitted') RETURNING id",
        {"aid": account_id, "code": code},
    )
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO oms_position "
                "(account_id, code, qty_total, qty_available, frozen_qty, "
                " cost_price, last_price) "
                "VALUES (:aid, :code, 200, 200, 50, 10.0000, 10.000)"
            ),
            {"aid": account_id, "code": code},
        )
    # 填 60 股却没有任何成交明细。
    filled_order_id = await _insert(
        "INSERT INTO oms_order "
        "(account_id, code, side, price, qty, filled_qty, filled_amount, status) "
        "VALUES (:aid, :code, 'buy', 10.00, 100, 60, 600.00, 'partial') RETURNING id",
        {"aid": account_id, "code": code},
    )
    # 最新流水余额 99995 与账户 cash 99000 对不上；cash 与流水合计也对不上。
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO oms_ledger "
                "(account_id, trade_date, type, delta_cash, delta_qty, balance_after, "
                " note) "
                "VALUES (:aid, current_date, 'fee', -5.00, 0, 99995.00, 'dirty probe')"
            ),
            {"aid": account_id},
        )
    return {
        "tag": tag,
        "code": code,
        "account_id": account_id,
        "filled_order_id": filled_order_id,
    }


async def _drop_fixture(fixture: dict) -> None:
    account_id = fixture["account_id"]
    async with session_scope() as session:
        for table in ("oms_trade", "oms_ledger", "oms_order", "oms_position"):
            await session.execute(
                text(f"delete from {table} where account_id = :aid"),
                {"aid": account_id},
            )
        await session.execute(
            text("delete from capital_account where id = :aid"), {"aid": account_id}
        )


def _mentions(findings: list[dict], needle: str) -> list[dict]:
    return [f for f in findings if needle in json.dumps(f, default=str, ensure_ascii=False)]


async def test_clean_account_has_no_findings(require_db: None) -> None:
    fixture = await _seed_clean()
    try:
        async with session_scope() as session:
            findings = await run_reconciliation(session)
        hits = _mentions(findings, fixture["code"])
        assert hits == [], f"干净探针被误报：{hits}"
        assert _mentions(findings, str(fixture["account_id"])) == []
    finally:
        await _drop_fixture(fixture)


async def test_dirty_account_triggers_each_cross_row_query(require_db: None) -> None:
    clean = await _seed_clean()
    dirty = await _seed_dirty()
    try:
        async with session_scope() as session:
            findings = await run_reconciliation(session)
        dirty_hits = _mentions(findings, str(dirty["account_id"]))
        order_hits = _mentions(findings, str(dirty["filled_order_id"]))
        by_query = {f["query"] for f in dirty_hits + order_hits}
        assert CROSS_ROW_QUERIES <= by_query, (
            f"脏探针漏报：{sorted(CROSS_ROW_QUERIES - by_query)}；"
            f"全部命中：{sorted(by_query)}"
        )
        assert any(f["query"] == "order_filled_vs_trades" for f in order_hits)
        # 同一批结果里干净探针仍不应被报出。
        assert _mentions(findings, clean["code"]) == []
    finally:
        await _drop_fixture(dirty)
        await _drop_fixture(clean)
