"""item 371 真库：报名费从用户本金池扣，比赛账户起手现金 == 初始资金。

为什么必须真库：`charge_pool_fee` / `refund_pool_fee` 走的是
`trading_repo_scope()` 自己开的会话——池子行锁、`capital_transfer` 的
`uq_capital_transfer_dedupe` 部分唯一索引、账户与池同一个事务里的加减，假 repo
只能证明「调用了哪个方法」，看不出「池子真的少了 fee、比赛账户真的没动、
重复调用不重复扣」。所以这条用例直接打真库。

四个场景：池够 / 池差 1 分 / 开赛前取消 / 开赛后主动退赛。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import date, timedelta
from decimal import Decimal
from typing import NamedTuple

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.competition.application.contests import (
    CancelContest,
    CancelEntry,
    JoinContest,
    SettleContest,
    WithdrawContest,
)
from app.competition.domain.models import (
    DURATION_DAYS,
    Contest,
    ContestStatus,
    Duration,
    EntryStatus,
)
from app.competition.infrastructure.adapters import SqlAgentDirectory, TradingAccountAdapter
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.core.config import settings
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict, DataUnavailable
from tests.calendar_fixtures import FakeCalendarPort

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

INITIAL = Decimal("100000.00")
FEE = Decimal("2000.00")
#: 池子给「初始资金 + 报名费」正好够用，多一分都不给，好断言扣完为 0。
POOL = INITIAL + FEE


class Seeded(NamedTuple):
    agent_id: uuid.UUID
    agent_principal_id: uuid.UUID
    owner_user_id: uuid.UUID
    owner_principal_id: uuid.UUID


def _trading(market: object | None = None) -> TradingAccountAdapter:
    """报名链路不摸行情源；只有「退赛折算持仓」的用例才需要传行情。"""
    return TradingAccountAdapter(settings, market)  # type: ignore[arg-type]


class _QuoteBook:
    """只回答价格的最小行情源：缺的票不返回（等于行情没有这一只）。"""

    def __init__(self, prices: dict[str, str]) -> None:
        self._prices = {code: Decimal(price) for code, price in prices.items()}

    async def quotes(self, codes: list[str]):
        from datetime import datetime

        from app.marketdata.domain.models import Quote

        now = datetime.now()
        return {
            code: Quote(
                code=code,
                name=code,
                price=price,
                change_pct=Decimal(0),
                prev_close=price,
                limit_up=None,
                limit_down=None,
                volume=0,
                amount=Decimal(0),
                as_of=now,
                ingested_at=now,
            )
            for code in codes
            if (price := self._prices.get(code)) is not None
        }


async def _seed_agent(*, pool_available: Decimal) -> Seeded:
    """造一个「有 owner 的临时 agent + 一个指定额度的本金池」。"""
    tag = f"item371-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        owner_principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) VALUES ('user', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        owner_user_id = (
            await session.execute(
                text(
                    "INSERT INTO user_account "
                    "(principal_id, username, password_hash, display_name, status) "
                    "VALUES (:pid, :username, 'x', :tag, 'active') RETURNING id"
                ),
                {"pid": owner_principal_id, "username": tag, "tag": tag},
            )
        ).scalar_one()
        agent_principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) VALUES ('agent', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                    "owner_user_id, status) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, :owner, 'active') "
                    "RETURNING id"
                ),
                {
                    "pid": agent_principal_id,
                    "name": tag,
                    "ns": f"agent.{tag}",
                    "owner": owner_user_id,
                },
            )
        ).scalar_one()
        await session.execute(
            text("INSERT INTO wake_policy (agent_id) VALUES (:aid)"), {"aid": agent_id}
        )
        await session.execute(
            text(
                "INSERT INTO user_capital (principal_id, total_capital, available_capital) "
                "VALUES (:pid, :total, :available)"
            ),
            {
                "pid": owner_principal_id,
                "total": pool_available,
                "available": pool_available,
            },
        )
        await session.commit()
    return Seeded(agent_id, agent_principal_id, owner_user_id, owner_principal_id)


async def _create_contest(*, started: bool) -> int:
    start = date.today() - timedelta(days=1) if started else date.today() + timedelta(days=7)
    contest = Contest(
        id=None,
        name="报名费池扣用例赛",
        start_date=start,
        end_date=start + timedelta(days=DURATION_DAYS[Duration.SPRINT_30]),
        duration=Duration.SPRINT_30,
        # 开赛前用 applying（phase 按日期推导），开赛后用 running——两者都不是
        # 管理员显式终态，`phase()` 才会按日期走。
        status=ContestStatus.RUNNING if started else ContestStatus.APPLYING,
        entry_fee=FEE,
        initial_capital=INITIAL,
    )
    async with session_scope() as session:
        created = await SqlContestRepository(session).create_contest(contest)
        assert created.id is not None
        return created.id


async def _drop(contest_ids: list[int], seeded: Seeded | None) -> None:
    """按外键反向清干净：事件 → 报名 → 比赛 → 账户/流水/池 → agent → principal。

    事件要清两拨：`subject_type='contest'`（`contest.*`）与 `subject_type='account'`
    （`trading.capital_changed`，`subject_id` 是账户 id）——后者是分配/退报名费时
    `announce_capital_change` 发的定向事件，留着会污染 `test_labels_inventory` 的真库口径。
    """
    async with session_scope() as session:
        account_ids: list[uuid.UUID] = []
        if seeded is not None:
            # 比赛账户挂在 **agent** principal 上（`ensure_account(agent.principal_id, ...)`），
            # 本金池挂在 owner user principal 上——两边都要查，漏一边会留下孤儿事件。
            account_ids = list(
                (
                    await session.execute(
                        text(
                            "SELECT id FROM capital_account "
                            "WHERE principal_id = ANY(:pids)"
                        ),
                        {
                            "pids": [
                                str(seeded.owner_principal_id),
                                str(seeded.agent_principal_id),
                            ]
                        },
                    )
                )
                .scalars()
                .all()
            )

        event_ids: list[int] = []
        if contest_ids:
            event_ids += (
                (
                    await session.execute(
                        text(
                            "SELECT id FROM event WHERE subject_type = 'contest' "
                            "AND subject_id = ANY(:ids)"
                        ),
                        {"ids": [str(cid) for cid in contest_ids]},
                    )
                )
                .scalars()
                .all()
            )
        if account_ids:
            event_ids += (
                (
                    await session.execute(
                        text(
                            "SELECT id FROM event WHERE subject_type = 'account' "
                            "AND subject_id = ANY(:ids)"
                        ),
                        {"ids": [str(aid) for aid in account_ids]},
                    )
                )
                .scalars()
                .all()
            )
        if event_ids:
            await session.execute(
                text("DELETE FROM wake_queue WHERE event_id = ANY(:ids)"),
                {"ids": list(event_ids)},
            )
            await session.execute(
                text("DELETE FROM event WHERE id = ANY(:ids)"), {"ids": list(event_ids)}
            )

        if contest_ids:
            await session.execute(
                text("DELETE FROM contest_entry WHERE contest_id = ANY(:ids)"),
                {"ids": contest_ids},
            )
            await session.execute(
                text("DELETE FROM contest WHERE id = ANY(:ids)"), {"ids": contest_ids}
            )
        if seeded is not None:
            if account_ids:
                # 锁定本测试账户，防止并发日结在清理子表后重新插入 oms_roll。
                await session.execute(
                    text("SELECT id FROM capital_account WHERE id = ANY(:ids) FOR UPDATE"),
                    {"ids": list(account_ids)},
                )
                for table in (
                    "oms_roll",
                    "account_equity_daily",
                    "oms_ledger",
                    "oms_position",
                    "oms_order",
                    "agent_account_binding",
                ):
                    await session.execute(
                        text(f"DELETE FROM {table} WHERE account_id = ANY(:ids)"),
                        {"ids": list(account_ids)},
                    )
                await session.execute(
                    text("DELETE FROM capital_account WHERE id = ANY(:ids)"),
                    {"ids": list(account_ids)},
                )
            await session.execute(
                text("DELETE FROM capital_transfer WHERE principal_id = :pid"),
                {"pid": seeded.owner_principal_id},
            )
            await session.execute(
                text("DELETE FROM user_capital WHERE principal_id = :pid"),
                {"pid": seeded.owner_principal_id},
            )
            await session.execute(
                text("DELETE FROM wake_policy WHERE agent_id = :aid"),
                {"aid": seeded.agent_id},
            )
            await session.execute(
                text("DELETE FROM agent WHERE id = :aid"), {"aid": seeded.agent_id}
            )
            await session.execute(
                text("DELETE FROM user_account WHERE id = :uid"), {"uid": seeded.owner_user_id}
            )
            await session.execute(
                text("DELETE FROM principal WHERE id IN (:apid, :opid)"),
                {"apid": seeded.agent_principal_id, "opid": seeded.owner_principal_id},
            )
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def seeded() -> AsyncIterator[Seeded]:
    created = await _seed_agent(pool_available=POOL)
    try:
        yield created
    finally:
        await _drop([], created)


async def _join(contest_id: int, agent_id: uuid.UUID) -> dict:
    async with session_scope() as session:
        return await JoinContest(
            SqlContestRepository(session), SqlAgentDirectory(), _trading()
        ).execute(contest_id=contest_id, agent_id=agent_id)


async def _pool_state(principal_id: uuid.UUID) -> tuple[Decimal, Decimal]:
    """(total_capital, available_capital)。"""
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "SELECT total_capital, available_capital FROM user_capital "
                    "WHERE principal_id = :pid"
                ),
                {"pid": principal_id},
            )
        ).one()
    return row[0], row[1]


async def _contest_account(contest_id: int) -> tuple[Decimal, Decimal, Decimal] | None:
    """(initial_capital, cash, withdrawable_cash)。"""
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "SELECT initial_capital, cash, withdrawable_cash FROM capital_account "
                    "WHERE contest_id = :cid"
                ),
                {"cid": contest_id},
            )
        ).one_or_none()
    return None if row is None else (row[0], row[1], row[2])


async def _transfers(principal_id: uuid.UUID) -> list[tuple[str, Decimal, str]]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT kind, amount, note FROM capital_transfer "
                    "WHERE principal_id = :pid ORDER BY id"
                ),
                {"pid": principal_id},
            )
        ).all()
    return [(row[0], row[1], row[2]) for row in rows]


async def _entry(contest_id: int) -> tuple[str, uuid.UUID | None] | None:
    async with session_scope() as session:
        row = (
            await session.execute(
                text("SELECT status, account_id FROM contest_entry WHERE contest_id = :cid"),
                {"cid": contest_id},
            )
        ).one_or_none()
    return None if row is None else (row[0], row[1])


async def _account_archived(contest_id: int):
    """比赛账户的归档时间（未归档为 None）。"""
    async with session_scope() as session:
        return (
            await session.execute(
                text("SELECT archived_at FROM capital_account WHERE contest_id = :cid"),
                {"cid": contest_id},
            )
        ).scalar_one_or_none()


async def _bindings(account_id: uuid.UUID) -> int:
    """该账户未解绑的 agent 绑定条数（归档应清零）。"""
    async with session_scope() as session:
        return (
            await session.execute(
                text(
                    "SELECT count(*) FROM agent_account_binding "
                    "WHERE account_id = :aid AND revoked_at IS NULL"
                ),
                {"aid": account_id},
            )
        ).scalar_one()


async def _order_status(order_id: int) -> tuple[str, Decimal]:
    """(状态, 账户剩余冻结资金)——撤单应同时置 cancelled 并解冻。"""
    async with session_scope() as session:
        status = (
            await session.execute(
                text("SELECT status FROM oms_order WHERE id = :oid"), {"oid": order_id}
            )
        ).scalar_one()
        frozen = (
            await session.execute(
                text(
                    "SELECT frozen_cash FROM capital_account WHERE id = "
                    "(SELECT account_id FROM oms_order WHERE id = :oid)"
                ),
                {"oid": order_id},
            )
        ).scalar_one()
    return status, frozen


async def _seed_open_order(account_id: uuid.UUID, *, code: str, qty: int, price: Decimal) -> int:
    """造一笔在途买单，并按限价冻结账户资金（与下单链路同口径）。"""
    async with session_scope() as session:
        await session.execute(
            text("UPDATE capital_account SET frozen_cash = frozen_cash + :amt WHERE id = :aid"),
            {"amt": price * qty, "aid": account_id},
        )
        order_id = (
            await session.execute(
                text(
                    "INSERT INTO oms_order (account_id, code, side, price, qty) "
                    "VALUES (:aid, :code, 'buy', :price, :qty) RETURNING id"
                ),
                {"aid": account_id, "code": code, "price": price, "qty": qty},
            )
        ).scalar_one()
        await session.commit()
    return order_id


async def _seed_position(
    account_id: uuid.UUID,
    *,
    code: str,
    qty: int,
    cost: Decimal,
    last_price: Decimal | None = None,
) -> None:
    """造一只持仓并同步扣掉账户现金（等价于「已经买过一次」的账实状态）。"""
    async with session_scope() as session:
        await session.execute(
            text("UPDATE capital_account SET cash = cash - :amount WHERE id = :aid"),
            {"amount": cost * qty, "aid": account_id},
        )
        await session.execute(
            text(
                "INSERT INTO oms_position "
                "(account_id, code, qty_total, qty_available, frozen_qty, cost_price, last_price) "
                "VALUES (:aid, :code, :qty, :qty, 0, :cost, :last)"
            ),
            {
                "aid": account_id,
                "code": code,
                "qty": qty,
                "cost": cost,
                "last": cost if last_price is None else last_price,
            },
        )
        await session.commit()


# ------------------------------------------------- 1. 池够：fee 从池走，账户完整


async def test_join_charges_fee_from_pool_not_contest_account(seeded: Seeded) -> None:
    contest_id = await _create_contest(started=False)
    try:
        joined = await _join(contest_id, seeded.agent_id)

        assert joined["status"] == EntryStatus.ACTIVE.value
        # 比赛账户起手就是完整的初始资金——没有「开局 -1%」
        account = await _contest_account(contest_id)
        assert account == (INITIAL, INITIAL, Decimal("0.00"))
        # 池子扣掉「初始资金 + 报名费」，可用归零；总额同减，自检不变式
        # `total - available == Σ 未归档账户 initial_capital` 仍成立
        assert await _pool_state(seeded.owner_principal_id) == (INITIAL, Decimal("0.00"))
        # 两笔本金流水：先扣报名费、再分配 initial（审计 P2-02 调序：扣费在动本金之前）
        assert await _transfers(seeded.owner_principal_id) == [
            ("fee", FEE, f"contest:{contest_id}:entry"),
            ("allocate", INITIAL, f"contest:{contest_id}:capital"),
        ]
    finally:
        await _drop([contest_id], None)


# ------------------------------------------- 2. 池差 1 分：拒绝且不落任何写入


async def test_join_rejects_when_pool_short_of_initial_plus_fee() -> None:
    seeded = await _seed_agent(pool_available=POOL - Decimal("0.01"))
    contest_id = await _create_contest(started=False)
    try:
        with pytest.raises(Conflict) as caught:
            await _join(contest_id, seeded.agent_id)
        assert caught.value.code == "contest.insufficient_funds"
        # 提示要写清两者金额
        assert str(INITIAL) in caught.value.message
        assert str(FEE) in caught.value.message

        # 池子一分没动、没有账户、没有报名、没有流水
        assert await _pool_state(seeded.owner_principal_id) == (POOL - Decimal("0.01"),) * 2
        assert await _contest_account(contest_id) is None
        assert await _entry(contest_id) is None
        assert await _transfers(seeded.owner_principal_id) == []
    finally:
        await _drop([contest_id], None)
        await _drop([], seeded)


# --------------------------------------- 3. 开赛前取消：fee + 本金全额回池、账户归档


async def test_cancel_entry_before_start_returns_fee_and_capital_to_pool(
    seeded: Seeded,
) -> None:
    """item 373：报名 → 取消 → 池子回到报名前原值，比赛账户归档且余额清零。"""
    contest_id = await _create_contest(started=False)
    try:
        await _join(contest_id, seeded.agent_id)
        # 分配不动 total；报名费从池里付给奖金池，total 同减
        assert await _pool_state(seeded.owner_principal_id) == (POOL - FEE, Decimal("0.00"))

        async with session_scope() as session:
            cancelled = await CancelEntry(SqlContestRepository(session), _trading()).execute(
                contest_id=contest_id, agent_id=seeded.agent_id
            )

        assert cancelled["status"] == EntryStatus.CANCELLED.value
        assert cancelled["capital_returned"]["refunded"] == str(INITIAL)
        # 池子原值回来了：报名费回池 + 本金从比赛账户回流，total 不动
        assert await _pool_state(seeded.owner_principal_id) == (POOL, POOL)
        # 比赛账户已归档：余额清零、解绑、不可再交易
        assert await _contest_account(contest_id) == (
            Decimal("0.00"),
            Decimal("0.00"),
            Decimal("0.00"),
        )
        assert await _account_archived(contest_id) is not None
        assert await _bindings((await _entry(contest_id))[1]) == 0
        assert await _transfers(seeded.owner_principal_id) == [
            ("fee", FEE, f"contest:{contest_id}:entry"),
            ("allocate", INITIAL, f"contest:{contest_id}:capital"),
            ("refund", FEE, f"contest:{contest_id}:entry:refund"),
            ("refund", INITIAL, "归档退回本金池"),
        ]
        assert (await _entry(contest_id))[0] == EntryStatus.CANCELLED.value
    finally:
        await _drop([contest_id], None)


async def test_cancel_entry_twice_does_not_double_refund(seeded: Seeded) -> None:
    """重复取消被状态机挡住，且账户收口本身幂等（本金不二次回流）。"""
    contest_id = await _create_contest(started=False)
    try:
        await _join(contest_id, seeded.agent_id)
        async with session_scope() as session:
            await CancelEntry(SqlContestRepository(session), _trading()).execute(
                contest_id=contest_id, agent_id=seeded.agent_id
            )
        with pytest.raises(Conflict) as caught:
            async with session_scope() as session:
                await CancelEntry(SqlContestRepository(session), _trading()).execute(
                    contest_id=contest_id, agent_id=seeded.agent_id
                )
        assert caught.value.code == "contest.entry_not_active"
        # 再直调一次收口（模拟重试绕过状态机）：已归档账户空操作
        released = await _trading().release_contest_account(
            (await _entry(contest_id))[1],
            note="重试",
            dedupe_prefix=f"contest:{contest_id}:cancel:{seeded.agent_id}",
        )
        assert released is not None
        assert released.refunded == Decimal("0.00")
        assert [row[0] for row in await _transfers(seeded.owner_principal_id)] == [
            "fee",
            "allocate",
            "refund",
            "refund",
        ]
        assert await _pool_state(seeded.owner_principal_id) == (POOL, POOL)
    finally:
        await _drop([contest_id], None)


# ------------------------ 4. 开赛后主动退赛：本金按当时市值回流、报名费不退


async def test_withdraw_after_start_returns_market_value_and_keeps_fee(
    seeded: Seeded,
) -> None:
    """item 373：持仓按最新价折现回池（不是按 initial_capital），报名费留在奖金池。"""
    contest_id = await _create_contest(started=True)
    try:
        await _join(contest_id, seeded.agent_id)
        account_id = (await _entry(contest_id))[1]
        # 用掉 1 万现金买 1000 股 @10（只改账户与持仓两处，账务口径按真实现算）
        await _seed_position(account_id, code="600519", qty=1000, cost=Decimal("10.00"))
        assert await _pool_state(seeded.owner_principal_id) == (POOL - FEE, Decimal("0.00"))

        async with session_scope() as session:
            withdrawn = await WithdrawContest(
                SqlContestRepository(session), _trading(market=_QuoteBook({"600519": "12.00"}))
            ).execute(contest_id=contest_id, agent_id=seeded.agent_id, reason="策略失效")

        assert withdrawn["status"] == EntryStatus.WITHDRAWN.value
        # 折算：90000 现金 + 1000 股 @12 = 102000 回流，报名费 2000 不退
        assert withdrawn["capital_returned"]["refunded"] == "102000.00"
        assert withdrawn["capital_returned"]["converted"] == "12000.00"
        assert withdrawn["capital_returned"]["positions"][0]["price_source"] == "quote"
        # 本金按市值回来：总额 = 池子 - 报名费 + 浮盈 2000，可用同额（账户已归档不占本金）
        assert await _pool_state(seeded.owner_principal_id) == (
            POOL - FEE + Decimal("2000.00"),
            POOL - FEE + Decimal("2000.00"),
        )
        assert await _contest_account(contest_id) == (
            Decimal("0.00"),
            Decimal("0.00"),
            Decimal("0.00"),
        )
        assert await _account_archived(contest_id) is not None
        assert [row[0] for row in await _transfers(seeded.owner_principal_id)] == [
            "fee",
            "allocate",
            "refund",
        ]
        assert (await _entry(contest_id))[0] == EntryStatus.WITHDRAWN.value
    finally:
        await _drop([contest_id], None)


async def test_withdraw_twice_does_not_double_refund(seeded: Seeded) -> None:
    """重复退赛被状态机挡住；账户收口再跑一遍是空操作，池子不再变。"""
    contest_id = await _create_contest(started=True)
    try:
        await _join(contest_id, seeded.agent_id)
        async with session_scope() as session:
            await WithdrawContest(SqlContestRepository(session), _trading()).execute(
                contest_id=contest_id, agent_id=seeded.agent_id
            )
        after_first = await _pool_state(seeded.owner_principal_id)

        with pytest.raises(Conflict) as caught:
            async with session_scope() as session:
                await WithdrawContest(SqlContestRepository(session), _trading()).execute(
                    contest_id=contest_id, agent_id=seeded.agent_id
                )
        assert caught.value.code == "contest.entry_not_active"

        released = await _trading().release_contest_account(
            (await _entry(contest_id))[1],
            note="重试",
            dedupe_prefix=f"contest:{contest_id}:withdraw:{seeded.agent_id}",
        )
        assert released is not None and released.refunded == Decimal("0.00")
        assert await _pool_state(seeded.owner_principal_id) == after_first
        assert [row[0] for row in await _transfers(seeded.owner_principal_id)].count("refund") == 1
    finally:
        await _drop([contest_id], None)


async def test_withdraw_cancels_open_orders_before_refunding(seeded: Seeded) -> None:
    """在途委托必须先撤：否则钱退回池子后 matcher 还能成交，把 cash 打负。"""
    contest_id = await _create_contest(started=True)
    try:
        await _join(contest_id, seeded.agent_id)
        account_id = (await _entry(contest_id))[1]
        order_id = await _seed_open_order(
            account_id, code="600519", qty=200, price=Decimal("50.00")
        )

        async with session_scope() as session:
            withdrawn = await WithdrawContest(SqlContestRepository(session), _trading()).execute(
                contest_id=contest_id, agent_id=seeded.agent_id
            )

        # 冻结的 1 万解冻后全额回流（不撤单的话只能退回 9 万）
        assert withdrawn["capital_returned"]["refunded"] == str(INITIAL)
        assert withdrawn["capital_returned"]["cancelled_orders"] == 1
        assert await _order_status(order_id) == ("cancelled", Decimal("0.00"))
    finally:
        await _drop([contest_id], None)


async def test_withdraw_refuses_when_no_price_available(seeded: Seeded) -> None:
    """持仓既无行情也无快照价：拒绝折算（不当 0），账户与池子都不动。"""
    contest_id = await _create_contest(started=True)
    try:
        await _join(contest_id, seeded.agent_id)
        account_id = (await _entry(contest_id))[1]
        await _seed_position(
            account_id, code="000001", qty=100, cost=Decimal("10.00"), last_price=Decimal("0.00")
        )
        before = await _pool_state(seeded.owner_principal_id)

        with pytest.raises(DataUnavailable) as caught:
            async with session_scope() as session:
                await WithdrawContest(
                    SqlContestRepository(session), _trading(market=_QuoteBook({}))
                ).execute(contest_id=contest_id, agent_id=seeded.agent_id)

        assert caught.value.code == "contest.price_unavailable"
        assert await _pool_state(seeded.owner_principal_id) == before
        assert await _account_archived(contest_id) is None
        assert (await _entry(contest_id))[0] == EntryStatus.ACTIVE.value
    finally:
        await _drop([contest_id], None)


# --------------- 5. item 379：旧代码遗留的「已退出但账户未归档」兜底收口


async def _force_entry_status(contest_id: int, status: EntryStatus) -> None:
    """模拟历史代码留下的状态：报名已退出，但比赛账户没归档、本金没回池。"""
    async with session_scope() as session:
        await session.execute(
            text("UPDATE contest_entry SET status = :status WHERE contest_id = :cid"),
            {"status": status.value, "cid": contest_id},
        )
        await session.commit()


async def test_cancel_contest_releases_account_of_withdrawn_entry(seeded: Seeded) -> None:
    """item 379：整场取消时，已退赛但账户没归档的报名也要收口（不只 ACTIVE）。"""
    contest_id = await _create_contest(started=True)
    try:
        await _join(contest_id, seeded.agent_id)
        account_id = (await _entry(contest_id))[1]
        # 旧代码退赛只改状态：账户与本金原样留在比赛户里
        await _force_entry_status(contest_id, EntryStatus.WITHDRAWN)
        assert await _account_archived(contest_id) is None
        assert await _pool_state(seeded.owner_principal_id) == (POOL - FEE, Decimal("0.00"))

        async with session_scope() as session:
            result = await CancelContest(SqlContestRepository(session), _trading()).execute(
                contest_id=contest_id, reason="owner 取消"
            )

        # 报名费不退（已退赛），但账户收口：余额清零、解绑、本金回池
        assert result["refunded"] == 0
        assert await _contest_account(contest_id) == (
            Decimal("0.00"),
            Decimal("0.00"),
            Decimal("0.00"),
        )
        assert await _account_archived(contest_id) is not None
        assert await _bindings(account_id) == 0
        assert await _pool_state(seeded.owner_principal_id) == (POOL - FEE, INITIAL)
        assert [row[0] for row in await _transfers(seeded.owner_principal_id)] == [
            "fee",
            "allocate",
            "refund",
        ]
        # 报名状态保持 withdrawn，不被整场取消覆盖成 cancelled
        assert (await _entry(contest_id))[0] == EntryStatus.WITHDRAWN.value
    finally:
        await _drop([contest_id], None)


async def test_settle_releases_account_of_withdrawn_entry(seeded: Seeded) -> None:
    """item 379：结算收口取全部报名，而不是榜单（榜单跳过 WITHDRAWN）。"""
    contest_id = await _create_contest(started=True)
    try:
        await _join(contest_id, seeded.agent_id)
        account_id = (await _entry(contest_id))[1]
        await _force_entry_status(contest_id, EntryStatus.WITHDRAWN)
        # 赛期已过 → phase=SETTLING，允许结算；报名已退赛，榜单里没有它
        async with session_scope() as session:
            await session.execute(
                text("UPDATE contest SET end_date = :end WHERE id = :cid"),
                {"end": date.today() - timedelta(days=1), "cid": contest_id},
            )
            await session.commit()

        async with session_scope() as session:
            result = await SettleContest(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                _trading(),
                # 本用例只有退赛报名、没有竞争报名（不需要末日快照），日历不会被查询。
                FakeCalendarPort(),
            ).execute(contest_id=contest_id)

        assert result["paid"] == []
        assert len(result["released"]) == 1
        assert result["released"][0]["refunded"] == str(INITIAL)
        assert await _account_archived(contest_id) is not None
        assert await _bindings(account_id) == 0
        assert await _contest_account(contest_id) == (
            Decimal("0.00"),
            Decimal("0.00"),
            Decimal("0.00"),
        )
        assert await _pool_state(seeded.owner_principal_id) == (POOL - FEE, INITIAL)
    finally:
        await _drop([contest_id], None)
