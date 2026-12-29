"""item 108 P2-02 真库：报名失败不许把本金滞留成「无报名的比赛账户」。

为什么必须真库：扣费与注资是**两段真事务**——`charge_pool_fee` 会锁本金池并按业务键
净额记账，`allocate_capital` 会锁池再动账户；Fake 只能证明「调用了哪个方法」，看不出
池子余额、比赛账户现金、流水顺序是否真的回到了失败前的状态。而审计 P2-02 的根因
正是「先注资、后扣费」的提交顺序。

场景一（审计 Fake 的真账版）：扣费返回 False → 报名失败。修复后扣费发生在建户/注资
之前：没有账户、没有注资、池子分文未动；重试正常建户注资并扣费一次。

场景二（验资后被抽干）：验资通过、扣费成功后本金池已不够注资 → 注资失败。修复后
报名费按业务键原路退回（净额幂等），没有报名、没有本金滞留；补足池子后重试成功。

场景三（评审 P2-D，**本 PR 的关键补全**）：扣费 + 注资都成功、`create_entry` 失败
（崩溃窗口）。账户与注资留在原地等重试（`uq_capital_account_contest_agent` 只允许
(contest, agent) 一行，归档就再也建不出来），报名费退回。重试必须**只补报名费**：
验资若再按「初始资金 + 报名费」整笔要求，池子就不够，10 万本金永久滞留。

场景四（评审 P2-A 配套）：运维用 `--apply-no-entry` 显式收口了那个崩溃窗口账户，
agent 之后再重试——唯一索引含已归档行，建不出第二个账户，应该是
`409 contest.account_archived`，不是原始 `IntegrityError`（500）。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.competition.application.contests import JoinContest
from app.competition.infrastructure.adapters import SqlAgentDirectory, TradingAccountAdapter
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.core.config import settings
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict
from tests.test_contest_entry_fee_pool import (
    FEE,
    INITIAL,
    POOL,
    _create_contest,
    _drop,
    _entry,
    _pool_state,
    _seed_agent,
    _trading,
    _transfers,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")


class _ChargeFailsOnce(TradingAccountAdapter):
    """首次 `charge_pool_fee` 返回 False（模拟验资后池子被另一请求抽走）。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fail_next = True

    async def charge_pool_fee(
        self,
        principal_id,
        amount,
        *,
        note: str = "",
        dedupe_key: str | None = None,
    ) -> bool:
        if self.fail_next:
            self.fail_next = False
            return False
        return await super().charge_pool_fee(
            principal_id, amount, note=note, dedupe_key=dedupe_key
        )


class _PoolDrainedAfterCheck(TradingAccountAdapter):
    """验资放行后池子被抽干：扣费能过（只差注资的额度），注资真失败。"""

    async def ensure_pool_funds(self, principal_id, required, **kwargs) -> None:
        return None


class _EntryWriteFailsOnce(SqlContestRepository):
    """首次 `create_entry` 抛错（模拟 entry 写库失败/进程崩溃窗口）。"""

    def __init__(self, session) -> None:
        super().__init__(session)
        self.fail_next = True

    async def create_entry(self, entry):
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("模拟 entry 写入失败")
        return await super().create_entry(entry)


async def _accounts(
    contest_id: int,
) -> list[tuple[uuid.UUID, Decimal, Decimal, datetime | None]]:
    """该赛事全部比赛账户（含已归档）：(id, initial_capital, cash, archived_at)。"""
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT id, initial_capital, cash, archived_at FROM capital_account "
                    "WHERE contest_id = :cid ORDER BY creation_order"
                ),
                {"cid": contest_id},
            )
        ).all()
    return [(row[0], row[1], row[2], row[3]) for row in rows]


async def _join(contest_id: int, agent_id: uuid.UUID, trading) -> dict:
    async with session_scope() as session:
        return await JoinContest(
            SqlContestRepository(session), SqlAgentDirectory(), trading
        ).execute(contest_id=contest_id, agent_id=agent_id)


async def test_join_charge_failure_keeps_pool_whole_and_retry_funds_once() -> None:
    seeded = await _seed_agent(pool_available=POOL)
    contest_id = await _create_contest(started=False)
    try:
        with pytest.raises(Conflict) as caught:
            await _join(contest_id, seeded.agent_id, _ChargeFailsOnce(settings, None))
        assert caught.value.code == "contest.insufficient_funds"

        # 扣费失败发生在建户/注资之前：没有账户、没有报名、池子分文未动
        assert await _entry(contest_id) is None
        assert await _accounts(contest_id) == []
        assert await _pool_state(seeded.owner_principal_id) == (POOL, POOL)
        assert await _transfers(seeded.owner_principal_id) == []

        # 重试：真建户、真注资、真扣费一次
        joined = await _join(contest_id, seeded.agent_id, _trading())
        assert joined["status"] == "active"
        accounts = await _accounts(contest_id)
        assert len(accounts) == 1
        account_id, initial_capital, cash, archived_at = accounts[0]
        assert joined["account_id"] == account_id
        assert archived_at is None
        assert (initial_capital, cash) == (INITIAL, INITIAL)
        assert await _pool_state(seeded.owner_principal_id) == (
            POOL - FEE,
            Decimal("0.00"),
        )
        kinds = [row[0] for row in await _transfers(seeded.owner_principal_id)]
        assert kinds == ["fee", "allocate"]
    finally:
        await _drop([contest_id], None)
        await _drop([], seeded)


async def test_join_topup_failure_refunds_fee_and_keeps_no_capital() -> None:
    """扣费成功、注资失败：报名费退回，本金不滞留；补足池子后重试成功。"""
    seeded = await _seed_agent(pool_available=FEE)  # 只够报名费，不够初始资金
    contest_id = await _create_contest(started=False)
    try:
        with pytest.raises(Conflict) as caught:
            await _join(contest_id, seeded.agent_id, _PoolDrainedAfterCheck(settings, None))
        assert caught.value.code == "capital.insufficient"

        # 没有报名；报名费已按业务键退回（净额 0），没有本金注进比赛账户
        assert await _entry(contest_id) is None
        assert await _pool_state(seeded.owner_principal_id) == (FEE, FEE)
        accounts = await _accounts(contest_id)
        assert len(accounts) == 1  # 空账户：留给重试复用（唯一索引只允许一行）
        _, initial_capital, cash, archived_at = accounts[0]
        assert (initial_capital, cash) == (Decimal("0.00"), Decimal("0.00"))
        assert archived_at is None
        kinds = [row[0] for row in await _transfers(seeded.owner_principal_id)]
        assert kinds == ["fee", "refund"]  # 扣费 + 原路退回，没有注资

        # 补足本金池后重试：同一账户复用，真注资、真扣费
        async with session_scope() as session:
            await session.execute(
                text(
                    "UPDATE user_capital SET total_capital = :total, "
                    "available_capital = :available WHERE principal_id = :pid"
                ),
                {
                    "total": POOL,
                    "available": POOL,
                    "pid": seeded.owner_principal_id,
                },
            )
            await session.commit()
        joined = await _join(contest_id, seeded.agent_id, _trading())
        assert joined["status"] == "active"
        accounts = await _accounts(contest_id)
        assert len(accounts) == 1
        _, initial_capital, cash, _ = accounts[0]
        assert (initial_capital, cash) == (INITIAL, INITIAL)
        assert await _pool_state(seeded.owner_principal_id) == (
            POOL - FEE,
            Decimal("0.00"),
        )
        kinds = [row[0] for row in await _transfers(seeded.owner_principal_id)]
        assert kinds == ["fee", "refund", "fee", "allocate"]
    finally:
        await _drop([contest_id], None)
        await _drop([], seeded)


async def test_join_retry_after_entry_write_failure_needs_only_the_fee() -> None:
    """崩溃窗口后重试只补报名费，本金不再要求第二份（评审 P2-D）。

    池子恰好 = 初始资金 + 报名费：第一次报名注资 10 万后池子只剩报名费，entry 写
    失败、报名费退回。验资若仍按整笔要求（10.2 万），重试必然 insufficient——账户
    又不能归档（唯一索引），10 万就永远锁在没有报名的比赛账户里。
    """
    seeded = await _seed_agent(pool_available=POOL)
    contest_id = await _create_contest(started=False)
    try:
        with pytest.raises(RuntimeError, match="模拟 entry 写入失败"):
            async with session_scope() as session:
                await JoinContest(
                    _EntryWriteFailsOnce(session), SqlAgentDirectory(), _trading()
                ).execute(contest_id=contest_id, agent_id=seeded.agent_id)

        # 崩溃窗口形态：账户已注资、没有报名、报名费已按业务键退回
        assert await _entry(contest_id) is None
        accounts = await _accounts(contest_id)
        assert len(accounts) == 1
        account_id, initial_capital, cash, archived_at = accounts[0]
        assert (initial_capital, cash) == (INITIAL, INITIAL)
        assert archived_at is None
        assert await _pool_state(seeded.owner_principal_id) == (POOL, FEE)
        kinds = [row[0] for row in await _transfers(seeded.owner_principal_id)]
        assert kinds == ["fee", "allocate", "refund"]

        # 重试：可用只剩报名费；真库重试验资只补差额，注资按业务键命中幂等
        joined = await _join(contest_id, seeded.agent_id, _trading())
        assert joined["status"] == "active"
        assert joined["account_id"] == account_id
        accounts = await _accounts(contest_id)
        assert len(accounts) == 1  # 复用同一行，不撞 uq_capital_account_contest_agent
        _, initial_capital, cash, _ = accounts[0]
        assert (initial_capital, cash) == (INITIAL, INITIAL)
        assert await _pool_state(seeded.owner_principal_id) == (
            POOL - FEE,
            Decimal("0.00"),
        )
        # 没有第二条 allocate：注资按 dedupe_key 命中，钱只动过一次
        kinds = [row[0] for row in await _transfers(seeded.owner_principal_id)]
        assert kinds == ["fee", "allocate", "refund", "fee"]
    finally:
        await _drop([contest_id], None)
        await _drop([], seeded)


async def test_join_after_operator_archived_retry_account_is_clean_conflict() -> None:
    """`--apply-no-entry` 收口后再重试：409 `contest.account_archived`，不是 500（评审 P2-A）。

    这个场景是运维显式选择了「该 agent 不会再报名」的代价，但代价应该是可解释的领域冲突：
    唯一索引 `uq_capital_account_contest_agent` 含已归档行，(contest, agent) 再也建不出
    第二个比赛账户，adapter 把 IntegrityError 翻成稳定错误码。
    """
    seeded = await _seed_agent(pool_available=POOL)
    contest_id = await _create_contest(started=False)
    try:
        with pytest.raises(RuntimeError, match="模拟 entry 写入失败"):
            async with session_scope() as session:
                await JoinContest(
                    _EntryWriteFailsOnce(session), SqlAgentDirectory(), _trading()
                ).execute(contest_id=contest_id, agent_id=seeded.agent_id)
        account_id = (await _accounts(contest_id))[0][0]

        # 运维显式收口（脚本 --apply-no-entry 走的就是 release_contest_account）
        released = await _trading().release_contest_account(
            account_id,
            note=f"reconcile:contest:{contest_id}:release",
            dedupe_prefix=f"reconcile:contest:{contest_id}:{seeded.agent_id}",
        )
        assert released is not None
        pool_after_archive = await _pool_state(seeded.owner_principal_id)

        with pytest.raises(Conflict) as caught:
            await _join(contest_id, seeded.agent_id, _trading())
        assert caught.value.code == "contest.account_archived"
        # 失败的重试不动钱：报名费扣了又按业务键退回，池子回到收口后的状态
        assert await _pool_state(seeded.owner_principal_id) == pool_after_archive
        assert await _entry(contest_id) is None
    finally:
        await _drop([contest_id], None)
        await _drop([], seeded)
