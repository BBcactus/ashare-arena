"""真库并发回归（数据一致性 P2-3）：同 `idempotency_key` 并发下单只能有一笔副作用。

基线缺陷：`place_order` 先 `find_order_by_idempotency` 预检、到 `add_order` 才
INSERT，两个同键请求并发时都能过预检。后到者在 INSERT 撞
`uq_oms_order_idempotency_key`，`IntegrityError` 一路冒到 FastAPI 兜底 500，
而正确语义是**回放原单**（200 / `duplicate=true`），不是拒单也不是 500。

为什么要真库 + 行锁屏障：竞态窗口只有真 Postgres 的行锁等待能固定。用例让第三个
会话先 `SELECT ... FOR UPDATE` 锁住持仓行，两路 SELL 都通过预检（事件信号）后
卡在 `get_position(for_update=True)` 上；放行后先到者入队提交，后到者带着
「预检时还没有单」的认知继续 INSERT —— 必然撞唯一约束，不靠 sleep 猜时序。

同时守两条：
- 同键并发 → 两路都成功（200/duplicate）、只有 1 张委托、只冻结 1 份；
- 不同键并发 → 互不影响，2 张委托、冻结 2 份（修复不能把正常单吞掉）。
"""
from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict
from app.trading.application.orders import (
    PlaceOrderCommand,
    place_order,
    replace_order,
)
from app.trading.domain.idempotency import DuplicateOrderIdempotencyError
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_atomicity_db import (
    CODE,
    NOW,
    _cleanup,
    _seed_account,
    _seed_position,
    _seed_security,
)
from tests.test_trading_order_flow import FakeMarket, _book, _quote, _settings

pytestmark = pytest.mark.asyncio(loop_scope="session")


class _SignalPrecheckRepo(SqlTradingRepository):
    """`find_order_by_idempotency` 首次返回 None 时置位：证明这一路已过「先查」预检。"""

    def __init__(self, session: AsyncSession, checked: asyncio.Event) -> None:
        super().__init__(session)
        self._checked = checked
        self._signalled = False

    async def find_order_by_idempotency(self, key: str):
        found = await super().find_order_by_idempotency(key)
        if found is None and not self._signalled:
            self._signalled = True
            self._checked.set()
        return found


async def _place_sell(
    *,
    key: str,
    principal_id: uuid.UUID,
    checked: asyncio.Event,
    results: list,
    errors: list[BaseException],
) -> None:
    async with session_scope() as session:
        repo = _SignalPrecheckRepo(session, checked)
        try:
            results.append(
                await place_order(
                    repo,
                    FakeMarket(_quote(), _book()),
                    _settings(),
                    PlaceOrderCommand(
                        code=CODE,
                        side="sell",
                        price=Decimal("10.00"),
                        qty=100,
                        idempotency_key=key,
                    ),
                    principal_id=principal_id,
                    now=NOW,
                )
            )
        except Exception as exc:  # noqa: BLE001 - 用例断言 errors 为空，保留原异常
            errors.append(exc)


async def _count(sql: str, **params: object) -> int:
    async with session_scope() as session:
        return int((await session.execute(text(sql), params)).scalar_one())


async def test_same_key_concurrent_sell_returns_original_order_once() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=1000)
    key = f"idem-same-{uuid.uuid4().hex[:12]}"

    holder_ready = asyncio.Event()
    release_holder = asyncio.Event()

    async def _hold_position_row() -> None:
        # 屏障：两路都过预检、卡在 get_position(for_update=True) 上，再放行
        async with session_scope() as holder:
            await holder.execute(
                text(
                    "select 1 from oms_position where account_id = :aid and code = :code"
                    " for update"
                ),
                {"aid": account_id, "code": CODE},
            )
            holder_ready.set()
            await release_holder.wait()
            await holder.rollback()

    holder_task = asyncio.create_task(_hold_position_row())
    checked = [asyncio.Event(), asyncio.Event()]
    results: list = []
    errors: list[BaseException] = []
    tasks: list[asyncio.Task] = []
    try:
        await asyncio.wait_for(holder_ready.wait(), timeout=10)
        tasks = [
            asyncio.create_task(
                _place_sell(
                    key=key,
                    principal_id=principal_id,
                    checked=checked[0],
                    results=results,
                    errors=errors,
                )
            ),
            asyncio.create_task(
                _place_sell(
                    key=key,
                    principal_id=principal_id,
                    checked=checked[1],
                    results=results,
                    errors=errors,
                )
            ),
        ]
        await asyncio.wait_for(
            asyncio.gather(checked[0].wait(), checked[1].wait()), timeout=10
        )
        release_holder.set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)

        assert errors == [], [repr(exc) for exc in errors]
        assert len(results) == 2, results
        assert all(result.ok for result in results)
        order_ids = {result.fact["id"] for result in results}
        assert len(order_ids) == 1, f"两路必须指向同一张委托：{order_ids}"
        duplicates = [bool(result.extra.get("duplicate")) for result in results]
        assert sorted(duplicates) == [False, True], duplicates

        # 只有一次副作用：1 张委托、卖单只冻结 1 份持仓、无成交无流水
        assert (
            await _count(
                "select count(*) from oms_order where idempotency_key = :key",
                key=key,
            )
            == 1
        )
        assert (
            await _count(
                "select count(*) from oms_order where account_id = :aid",
                aid=account_id,
            )
            == 1
        )
        assert (
            await _count(
                "select frozen_qty from oms_position where account_id = :aid and code = :code",
                aid=account_id,
                code=CODE,
            )
            == 100
        )
        assert (
            await _count(
                "select qty_total from oms_position where account_id = :aid and code = :code",
                aid=account_id,
                code=CODE,
            )
            == 1000
        )
        assert (
            await _count(
                "select count(*) from oms_ledger where account_id = :aid",
                aid=account_id,
            )
            == 0
        )
        assert (
            await _count(
                "select count(*) from oms_trade where account_id = :aid",
                aid=account_id,
            )
            == 0
        )
    finally:
        release_holder.set()
        for task in (holder_task, *tasks):
            if not task.done():
                task.cancel()
        await asyncio.gather(holder_task, *tasks, return_exceptions=True)
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_blank_idempotency_keys_are_null_and_do_not_collide() -> None:
    """P2-3：真库上 `""` / `"   "` 归一为 NULL——不占唯一键、不 500、跨账户不冲突。"""
    principals = [uuid.uuid4(), uuid.uuid4()]
    accounts: list[uuid.UUID] = []
    security_inserted = await _seed_security()
    try:
        for principal_id in principals:
            account_id = await _seed_account(principal_id)
            await _seed_position(account_id, qty=1000)
            accounts.append(account_id)

        results: list = []
        errors: list[BaseException] = []
        for principal_id in principals:
            for key in ("", "   "):
                await _place_sell(
                    key=key,
                    principal_id=principal_id,
                    checked=asyncio.Event(),
                    results=results,
                    errors=errors,
                )

        assert errors == [], [repr(exc) for exc in errors]
        assert len(results) == 4
        assert all(result.ok for result in results)
        assert all(not result.extra.get("duplicate") for result in results)
        assert len({(result.fact["account_id"], result.fact["id"]) for result in results}) == 4
        assert (
            await _count(
                "select count(*) from oms_order where account_id = any(:aids)"
                " and idempotency_key is null",
                aids=accounts,
            )
            == 4
        )
        assert (
            await _count(
                "select count(*) from oms_order where account_id = any(:aids)"
                " and idempotency_key = ''",
                aids=accounts,
            )
            == 0
        )
        for account_id in accounts:
            assert (
                await _count(
                    "select frozen_qty from oms_position"
                    " where account_id = :aid and code = :code",
                    aid=account_id,
                    code=CODE,
                )
                == 200
            )
    finally:
        for account_id, principal_id in zip(accounts, principals, strict=False):
            await _cleanup(
                account_id, principal_id, security_inserted=security_inserted
            )
        if not accounts:
            await _cleanup(
                uuid.uuid4(), principals[0], security_inserted=security_inserted
            )


class _DuplicateAddOrderRepo(SqlTradingRepository):
    """模拟 `replace_order` 落新单时撞唯一键：按 port 契约先回滚再抛。"""

    async def add_order(self, order):
        await self.session.rollback()
        raise DuplicateOrderIdempotencyError


async def test_replace_order_maps_duplicate_idempotency_error_to_conflict() -> None:
    """P3-3：`replace_order` 调 `add_order` 撞同键 → 409，不让非 DomainError 漏成 500。"""
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    try:
        key = f"replace-race-{uuid.uuid4().hex[:10]}"
        async with session_scope() as session:
            result = await place_order(
                SqlTradingRepository(session),
                FakeMarket(_quote(), _book()),
                _settings(),
                PlaceOrderCommand(
                    code=CODE,
                    side="buy",
                    price=Decimal("10.00"),
                    qty=100,
                    idempotency_key=key,
                ),
                principal_id=principal_id,
                now=NOW,
            )
        order_id = int(result.fact["id"])

        async with session_scope() as session:
            with pytest.raises(Conflict) as exc:
                await replace_order(
                    _DuplicateAddOrderRepo(session),
                    FakeMarket(_quote(), _book()),
                    _settings(),
                    order_id,
                    Decimal("10.00"),
                    200,
                    principal_id=principal_id,
                    now=NOW,
                )

        assert exc.value.code == "order.idempotency_conflict"
        # 事务已回滚：旧单保持 submitted、幂等键与数量原样
        async with session_scope() as session:
            row = (
                await session.execute(
                    text(
                        "select status, qty, idempotency_key from oms_order where id = :oid"
                    ),
                    {"oid": order_id},
                )
            ).one()
        assert (row.status, int(row.qty), row.idempotency_key) == (
            "submitted",
            100,
            key,
        )
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)


async def test_different_keys_concurrent_sell_both_succeed_independently() -> None:
    principal_id = uuid.uuid4()
    security_inserted = await _seed_security()
    account_id = await _seed_account(principal_id)
    await _seed_position(account_id, qty=1000)
    keys = [f"idem-a-{uuid.uuid4().hex[:12]}", f"idem-b-{uuid.uuid4().hex[:12]}"]

    results: list = []
    errors: list[BaseException] = []
    try:
        await asyncio.wait_for(
            asyncio.gather(
                _place_sell(
                    key=keys[0],
                    principal_id=principal_id,
                    checked=asyncio.Event(),
                    results=results,
                    errors=errors,
                ),
                _place_sell(
                    key=keys[1],
                    principal_id=principal_id,
                    checked=asyncio.Event(),
                    results=results,
                    errors=errors,
                ),
            ),
            timeout=15,
        )
        assert errors == [], [repr(exc) for exc in errors]
        assert len(results) == 2
        assert all(result.ok for result in results)
        order_ids = {result.fact["id"] for result in results}
        assert len(order_ids) == 2, f"不同幂等键必须各落一单：{order_ids}"
        assert all(not result.extra.get("duplicate") for result in results)
        assert (
            await _count(
                "select count(*) from oms_order where idempotency_key = any(:keys)",
                keys=keys,
            )
            == 2
        )
        assert (
            await _count(
                "select frozen_qty from oms_position where account_id = :aid and code = :code",
                aid=account_id,
                code=CODE,
            )
            == 200
        )
    finally:
        await _cleanup(account_id, principal_id, security_inserted=security_inserted)
