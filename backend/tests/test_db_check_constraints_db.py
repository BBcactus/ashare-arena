"""交易账务 / 投递账本库内 CHECK 约束真库契约（数据一致性 P2-6）。

两道契约：

1. `test_check_constraints_exist_and_validated`：32 条 `ck_*` 全部在 `pg_constraint`
   里且 `convalidated = true`（迁移直接 ADD+校验，不存在只对新行生效的 NOT VALID 残局）。
2. `test_check_constraint_rejects_dirty_row`：逐条用违反约束的 SQL 插入，必须抛
   `IntegrityError` 且错误文本里出现该约束名——证明是目标约束拦下的，不是别的列/外键顺手报错。

为什么逐条测：全量迁移后只要有一条拼错列名/写反不等号、或者干脆漏建，都必须在真库
上立刻红；假仓储看不到 CHECK。每条违反用例都在事务里回滚，不留脏行。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

EXPECTED_CONSTRAINTS = (
    # capital_account
    "ck_capital_account_cash_non_negative",
    "ck_capital_account_frozen_cash_non_negative",
    "ck_capital_account_withdrawable_cash_non_negative",
    "ck_capital_account_frozen_within_cash",
    # oms_position
    "ck_oms_position_qty_total_non_negative",
    "ck_oms_position_qty_available_non_negative",
    "ck_oms_position_frozen_qty_non_negative",
    "ck_oms_position_available_within_total",
    "ck_oms_position_frozen_within_available",
    # oms_order
    "ck_oms_order_qty_positive",
    "ck_oms_order_price_positive",
    "ck_oms_order_filled_qty_non_negative",
    "ck_oms_order_filled_qty_within_qty",
    "ck_oms_order_filled_amount_non_negative",
    "ck_oms_order_est_fee_non_negative",
    "ck_oms_order_side_valid",
    "ck_oms_order_status_valid",
    # oms_trade
    "ck_oms_trade_qty_positive",
    "ck_oms_trade_price_positive",
    "ck_oms_trade_amount_matches_price_qty",
    "ck_oms_trade_commission_non_negative",
    "ck_oms_trade_stamp_tax_non_negative",
    "ck_oms_trade_transfer_fee_non_negative",
    "ck_oms_trade_fee_sum",
    "ck_oms_trade_side_valid",
    "ck_oms_trade_match_type_valid",
    # event_delivery
    "ck_event_delivery_status_valid",
    "ck_event_delivery_mode_valid",
    "ck_event_delivery_attempts_non_negative",
    "ck_event_delivery_max_attempts_positive",
    # user_capital
    "ck_user_capital_total_capital_non_negative",
    "ck_user_capital_available_capital_non_negative",
)


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def require_db() -> AsyncIterator[None]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库就整组 skip（同其它真库用例）
        pytest.skip(f"CHECK 约束真库用例需要 DATABASE_URL：{exc}")
    yield


async def _expect_violation(
    sql: str, params: dict[str, Any], constraint: str | tuple[str, ...]
) -> None:
    allowed = (constraint,) if isinstance(constraint, str) else constraint
    with pytest.raises(IntegrityError) as caught:
        async with session_scope() as session:
            await session.execute(text(sql), params)
    message = str(caught.value)
    assert any(name in message for name in allowed), (
        f"期望 {allowed} 之一拦截，实际错误没有对应约束名：{message}"
    )


async def test_check_constraints_exist_and_validated(require_db: None) -> None:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT c.conname, c.convalidated "
                    "FROM pg_constraint c "
                    "WHERE c.contype = 'c' AND c.conname = ANY(:names)"
                ),
                {"names": list(EXPECTED_CONSTRAINTS)},
            )
        ).all()
    found = {name for name, _ in rows}
    missing = sorted(set(EXPECTED_CONSTRAINTS) - found)
    assert not missing, f"缺少 CHECK 约束：{missing}"
    unvalidated = sorted(name for name, validated in rows if not validated)
    assert not unvalidated, f"CHECK 约束未校验存量：{unvalidated}"


# ---------------------------------------------------------------- capital_account


@pytest.mark.parametrize(
    ("cash", "frozen", "withdrawable", "constraint"),
    [
        ("-0.01", "0", "0", "ck_capital_account_cash_non_negative"),
        ("100", "-0.01", "0", "ck_capital_account_frozen_cash_non_negative"),
        ("100", "0", "-0.01", "ck_capital_account_withdrawable_cash_non_negative"),
        ("100", "100.01", "0", "ck_capital_account_frozen_within_cash"),
    ],
)
async def test_capital_account_checks(
    require_db: None,
    cash: str,
    frozen: str,
    withdrawable: str,
    constraint: str,
) -> None:
    await _expect_violation(
        "INSERT INTO capital_account "
        "(principal_id, name, cash, frozen_cash, withdrawable_cash) "
        "VALUES (:pid, 'probe', :cash, :frozen, :withdrawable)",
        {
            "pid": uuid.uuid4(),
            "cash": Decimal(cash),
            "frozen": Decimal(frozen),
            "withdrawable": Decimal(withdrawable),
        },
        constraint,
    )


# ---------------------------------------------------------------- helpers


async def _new_account() -> uuid.UUID:
    async with session_scope() as session:
        return (
            await session.execute(
                text(
                    "INSERT INTO capital_account "
                    "(principal_id, name, initial_capital, cash, frozen_cash, "
                    " withdrawable_cash) "
                    "VALUES (:pid, 'probe', 100000, 100000, 0, 100000) RETURNING id"
                ),
                {"pid": uuid.uuid4()},
            )
        ).scalar_one()


async def _drop_account(account_id: uuid.UUID) -> None:
    async with session_scope() as session:
        for table in (
            "oms_trade",
            "oms_ledger",
            "oms_order_trigger",
            "oms_order",
            "oms_position",
        ):
            await session.execute(
                text(f"delete from {table} where account_id = :aid"),
                {"aid": account_id},
            )
        await session.execute(
            text("delete from capital_account where id = :aid"),
            {"aid": account_id},
        )


async def _new_order(account_id: uuid.UUID) -> int:
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    text(
                        "INSERT INTO oms_order "
                        "(account_id, code, side, price, qty, status) "
                        "VALUES (:aid, '600000', 'buy', 10.00, 100, 'submitted') "
                        "RETURNING id"
                    ),
                    {"aid": account_id},
                )
            ).scalar_one()
        )


# ---------------------------------------------------------------- oms_position


@pytest.mark.parametrize(
    ("total", "available", "frozen", "constraint"),
    [
        # 总量为负时，非负可卖量必同时违反 `available_within_total`（PG 报先命中的那条）。
        (
            -1,
            0,
            0,
            (
                "ck_oms_position_qty_total_non_negative",
                "ck_oms_position_available_within_total",
            ),
        ),
        # 可卖量为负时，非负冻结量必同时违反 `frozen_within_available`。
        (
            100,
            -1,
            0,
            (
                "ck_oms_position_qty_available_non_negative",
                "ck_oms_position_frozen_within_available",
            ),
        ),
        (100, 0, -1, "ck_oms_position_frozen_qty_non_negative"),
        (100, 101, 0, "ck_oms_position_available_within_total"),
        (100, 100, 101, "ck_oms_position_frozen_within_available"),
    ],
)
async def test_oms_position_checks(
    require_db: None,
    total: int,
    available: int,
    frozen: int,
    constraint: str | tuple[str, ...],
) -> None:
    account_id = await _new_account()
    try:
        await _expect_violation(
            "INSERT INTO oms_position "
            "(account_id, code, qty_total, qty_available, frozen_qty) "
            "VALUES (:aid, '600000', :total, :available, :frozen)",
            {
                "aid": account_id,
                "total": total,
                "available": available,
                "frozen": frozen,
            },
            constraint,
        )
    finally:
        await _drop_account(account_id)


# ---------------------------------------------------------------- oms_order


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"qty": 0}, "ck_oms_order_qty_positive"),
        ({"price": Decimal(0)}, "ck_oms_order_price_positive"),
        (
            {"filled_qty": -1},
            "ck_oms_order_filled_qty_non_negative",
        ),
        (
            {"filled_qty": 101},
            "ck_oms_order_filled_qty_within_qty",
        ),
        (
            {"filled_amount": Decimal("-0.01")},
            "ck_oms_order_filled_amount_non_negative",
        ),
        (
            {"est_fee": Decimal("-0.01")},
            "ck_oms_order_est_fee_non_negative",
        ),
        ({"side": "hold"}, "ck_oms_order_side_valid"),
        ({"status": "rejected"}, "ck_oms_order_status_valid"),
    ],
)
async def test_oms_order_checks(
    require_db: None,
    values: dict[str, Any],
    constraint: str,
) -> None:
    account_id = await _new_account()
    try:
        params: dict[str, Any] = {
            "aid": account_id,
            "side": "buy",
            "price": Decimal("10.00"),
            "qty": 100,
            "filled_qty": 0,
            "filled_amount": Decimal("0.00"),
            "est_fee": Decimal("0.00"),
            "status": "submitted",
        }
        params.update(values)
        await _expect_violation(
            "INSERT INTO oms_order "
            "(account_id, code, side, price, qty, filled_qty, filled_amount, "
            " est_fee, status) "
            "VALUES (:aid, '600000', :side, :price, :qty, :filled_qty, "
            " :filled_amount, :est_fee, :status)",
            params,
            constraint,
        )
    finally:
        await _drop_account(account_id)


# ---------------------------------------------------------------- oms_trade


_TRADE_DEFAULTS: dict[str, Any] = {
    "side": "buy",
    "price": Decimal("10.00"),
    "qty": 100,
    "amount": Decimal("1000.00"),
    "fee": Decimal("0.00"),
    "commission": Decimal("0.00"),
    "stamp_tax": Decimal("0.00"),
    "transfer_fee": Decimal("0.00"),
    "match_type": "continuous",
}


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"qty": 0, "amount": Decimal("0.00")}, "ck_oms_trade_qty_positive"),
        ({"price": Decimal(0), "amount": Decimal("0.00")}, "ck_oms_trade_price_positive"),
        (
            {"amount": Decimal("999.99")},
            "ck_oms_trade_amount_matches_price_qty",
        ),
        (
            {"fee": Decimal("1.00"), "commission": Decimal("-1.00"), "stamp_tax": Decimal("2.00")},
            "ck_oms_trade_commission_non_negative",
        ),
        (
            {"fee": Decimal("1.00"), "commission": Decimal("2.00"), "stamp_tax": Decimal("-1.00")},
            "ck_oms_trade_stamp_tax_non_negative",
        ),
        (
            {"fee": Decimal("1.00"), "commission": Decimal("2.00"), "transfer_fee": Decimal("-1.00")},
            "ck_oms_trade_transfer_fee_non_negative",
        ),
        (
            {"fee": Decimal("0.01")},
            "ck_oms_trade_fee_sum",
        ),
        ({"side": "hold"}, "ck_oms_trade_side_valid"),
        ({"match_type": "auction"}, "ck_oms_trade_match_type_valid"),
    ],
)
async def test_oms_trade_checks(
    require_db: None,
    values: dict[str, Any],
    constraint: str,
) -> None:
    account_id = await _new_account()
    order_id = await _new_order(account_id)
    try:
        params: dict[str, Any] = {"oid": order_id, "aid": account_id}
        params.update(_TRADE_DEFAULTS)
        params.update(values)
        await _expect_violation(
            "INSERT INTO oms_trade "
            "(order_id, account_id, code, side, price, qty, amount, fee, "
            " commission, stamp_tax, transfer_fee, match_type) "
            "VALUES (:oid, :aid, '600000', :side, :price, :qty, :amount, :fee, "
            " :commission, :stamp_tax, :transfer_fee, :match_type)",
            params,
            constraint,
        )
    finally:
        await _drop_account(account_id)


# ---------------------------------------------------------------- event_delivery


async def _new_event() -> tuple[int, str]:
    dedupe_key = f"ck-probe-{uuid.uuid4().hex}"
    async with session_scope() as session:
        event_id = int(
            (
                await session.execute(
                    text(
                        "INSERT INTO event "
                        "(type, subject_type, subject_id, dedupe_key, origin, trace_id, as_of) "
                        "VALUES ('system.probe', 'system', 'probe', :key, 'scheduler', "
                        " 'trace-ck', now()) RETURNING id"
                    ),
                    {"key": dedupe_key},
                )
            ).scalar_one()
        )
    return event_id, dedupe_key


async def _drop_event(dedupe_key: str) -> None:
    async with session_scope() as session:
        await session.execute(
            text("delete from event where dedupe_key = :key"), {"key": dedupe_key}
        )


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"status": "produced"}, "ck_event_delivery_status_valid"),
        ({"mode": "unknown"}, "ck_event_delivery_mode_valid"),
        ({"attempts": -1}, "ck_event_delivery_attempts_non_negative"),
        ({"max_attempts": 0}, "ck_event_delivery_max_attempts_positive"),
    ],
)
async def test_event_delivery_checks(
    require_db: None,
    values: dict[str, Any],
    constraint: str,
) -> None:
    event_id, dedupe_key = await _new_event()
    try:
        params: dict[str, Any] = {
            "eid": event_id,
            "mode": "targeted",
            "status": "delivered",
            "attempts": 0,
            "max_attempts": 5,
        }
        params.update(values)
        await _expect_violation(
            "INSERT INTO event_delivery "
            "(event_id, consumer_kind, consumer_id, mode, status, attempts, max_attempts) "
            "VALUES (:eid, 'webhook', :cid, :mode, :status, :attempts, :max_attempts)",
            {**params, "cid": f"probe-{uuid.uuid4().hex[:8]}"},
            constraint,
        )
    finally:
        await _drop_event(dedupe_key)


# ---------------------------------------------------------------- user_capital


@pytest.mark.parametrize(
    ("total", "available", "constraint"),
    [
        ("-0.01", "0", "ck_user_capital_total_capital_non_negative"),
        ("0", "-0.01", "ck_user_capital_available_capital_non_negative"),
    ],
)
async def test_user_capital_checks(
    require_db: None,
    total: str,
    available: str,
    constraint: str,
) -> None:
    await _expect_violation(
        "INSERT INTO user_capital (principal_id, total_capital, available_capital) "
        "VALUES (:pid, :total, :available)",
        {
            "pid": uuid.uuid4(),
            "total": Decimal(total),
            "available": Decimal(available),
        },
        constraint,
    )
