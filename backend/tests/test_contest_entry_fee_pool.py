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

from app.competition.application.contests import CancelEntry, JoinContest, WithdrawContest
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
from app.shared.kernel.errors import Conflict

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


def _trading() -> TradingAccountAdapter:
    """JoinContest 路径不摸行情源，market 传 None 即可。"""
    return TradingAccountAdapter(settings, None)  # type: ignore[arg-type]


async def _seed_agent(*, pool_available: Decimal) -> Seeded:
    """造一个「有 owner 的临时 agent + 一个指定额度的本金池」。"""
    tag = f"item371-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        owner_principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('user', :tag) RETURNING id"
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
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :tag) RETURNING id"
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
                ).scalars().all()
            )

        event_ids: list[int] = []
        if contest_ids:
            event_ids += (
                await session.execute(
                    text(
                        "SELECT id FROM event WHERE subject_type = 'contest' "
                        "AND subject_id = ANY(:ids)"
                    ),
                    {"ids": [str(cid) for cid in contest_ids]},
                )
            ).scalars().all()
        if account_ids:
            event_ids += (
                await session.execute(
                    text(
                        "SELECT id FROM event WHERE subject_type = 'account' "
                        "AND subject_id = ANY(:ids)"
                    ),
                    {"ids": [str(aid) for aid in account_ids]},
                )
            ).scalars().all()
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
                for table in ("account_equity_daily", "oms_ledger", "agent_account_binding"):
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
        # 两笔本金流水：分配 initial、报名费 fee
        assert await _transfers(seeded.owner_principal_id) == [
            ("allocate", INITIAL, f"contest:{contest_id}:capital"),
            ("fee", FEE, f"contest:{contest_id}:entry"),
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


# ------------------------------------------------ 3. 开赛前取消：fee 原路回池


async def test_cancel_entry_before_start_refunds_fee_to_pool(seeded: Seeded) -> None:
    contest_id = await _create_contest(started=False)
    try:
        joined = await _join(contest_id, seeded.agent_id)

        async with session_scope() as session:
            cancelled = await CancelEntry(
                SqlContestRepository(session), _trading()
            ).execute(contest_id=contest_id, agent_id=seeded.agent_id)

        assert cancelled["status"] == EntryStatus.CANCELLED.value
        # 报名费退回**本金池**（不是比赛账户）：池里回来 fee，initial 仍冻结在账户上
        assert await _pool_state(seeded.owner_principal_id) == (POOL, FEE)
        # 比赛账户这期间一分钱都没被动过
        assert await _contest_account(contest_id) == (INITIAL, INITIAL, Decimal("0.00"))
        assert await _transfers(seeded.owner_principal_id) == [
            ("allocate", INITIAL, f"contest:{contest_id}:capital"),
            ("fee", FEE, f"contest:{contest_id}:entry"),
            ("refund", FEE, f"contest:{contest_id}:entry:refund"),
        ]
        assert (await _entry(contest_id))[0] == EntryStatus.CANCELLED.value
        assert joined["status"] == EntryStatus.ACTIVE.value
    finally:
        await _drop([contest_id], None)


# --------------------------------------------- 4. 开赛后主动退赛：报名费不退


async def test_withdraw_after_start_keeps_fee_in_pool(seeded: Seeded) -> None:
    contest_id = await _create_contest(started=True)
    try:
        await _join(contest_id, seeded.agent_id)
        assert await _pool_state(seeded.owner_principal_id) == (INITIAL, Decimal("0.00"))

        async with session_scope() as session:
            withdrawn = await WithdrawContest(SqlContestRepository(session)).execute(
                contest_id=contest_id, agent_id=seeded.agent_id
            )

        assert withdrawn["status"] == EntryStatus.WITHDRAWN.value
        # 开赛后退赛不退报名费：池子仍是 0，没有 refund 流水
        assert await _pool_state(seeded.owner_principal_id) == (INITIAL, Decimal("0.00"))
        assert [kind for kind, _amount, _note in await _transfers(seeded.owner_principal_id)] == [
            "allocate",
            "fee",
        ]
    finally:
        await _drop([contest_id], None)
