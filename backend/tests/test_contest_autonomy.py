"""item 377 真库：赛事事件源（session_open / session_close / rank_moved / rival_action）。

为什么必须真库：事件要真落 `event` 表 + `wake_queue` 定向入队（`target_agent_id`），
名次快照要真落 `leaderboard_snapshot` 并作为下次对比基线，对手调仓信号要真查
`oms_trade` 当日成交额。假 repo 只能证明「调用了 emit」，看不出「事件到底进了谁的
唤醒队列、payload 对不对、快照有没有落库」。所以直接打真库。

场景：
1. 盘前首日唤醒：无昨日名次基线时 `session_open` 带 `first_day=True`、名次为空。
2. 收盘唤醒 + 名次跨阈值：种子化昨日快照后，今日名次跨过阈值才发 `rank_moved`。
3. 对手大额调仓：主要对手当日成交额/净值超过阈值，发 `rival_action` 且只发给对手。
4. 订阅补齐：参赛即订阅四类事件源（幂等）。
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

from app.competition.application.contest_autonomy import (
    ContestCatchupScan,
    ContestSessionClose,
    ContestSessionOpen,
    register_contest_catchup_jobs,
)
from app.competition.application.contests import JoinContest
from app.competition.domain.models import (
    CONTEST_RANK_MOVED_EVENT,
    CONTEST_RIVAL_ACTION_EVENT,
    CONTEST_SESSION_CLOSE_EVENT,
    CONTEST_SESSION_OPEN_EVENT,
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
from app.shared.kernel.time import now_cn, trade_date_of
from tests.calendar_fixtures import close_round_gate

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

INITIAL = Decimal("100000.00")
FEE = Decimal("1000.00")
POOL = INITIAL + FEE


class Seeded(NamedTuple):
    agent_id: uuid.UUID
    agent_principal_id: uuid.UUID
    owner_user_id: uuid.UUID
    owner_principal_id: uuid.UUID


def _trading() -> TradingAccountAdapter:
    """赛事事件源不摸行情源（无持仓时 snapshot 不调 market），market 传 None。"""
    return TradingAccountAdapter(settings, None)  # type: ignore[arg-type]


async def _seed_agent(tag: str) -> Seeded:
    """造一个「有 owner 的临时 agent + 一个恰好够用的本金池」。"""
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
                "total": POOL,
                "available": POOL,
            },
        )
        await session.commit()
    return Seeded(agent_id, agent_principal_id, owner_user_id, owner_principal_id)


async def _create_running_contest(
    *, rank_move_threshold: int = 3, rival_trade_ratio_threshold: float = 0.20
) -> int:
    """创建今天处于 running 的赛事，事件源阈值可配。"""
    start = date.today() - timedelta(days=1)
    contest = Contest(
        id=None,
        name=f"事件源用例赛-{uuid.uuid4().hex[:6]}",
        start_date=start,
        end_date=start + timedelta(days=DURATION_DAYS[Duration.SPRINT_30]),
        duration=Duration.SPRINT_30,
        status=ContestStatus.RUNNING,
        entry_fee=FEE,
        initial_capital=INITIAL,
        params={
            "rank_move_threshold": rank_move_threshold,
            "rival_trade_ratio_threshold": rival_trade_ratio_threshold,
        },
    )
    async with session_scope() as session:
        created = await SqlContestRepository(session).create_contest(contest)
        assert created.id is not None
        return created.id


async def _join(contest_id: int, agent_id: uuid.UUID) -> None:
    async with session_scope() as session:
        result = await JoinContest(
            SqlContestRepository(session), SqlAgentDirectory(), _trading()
        ).execute(contest_id=contest_id, agent_id=agent_id)
    assert result["status"] == EntryStatus.ACTIVE.value


async def _contest_account(contest_id: int, agent_id: uuid.UUID) -> uuid.UUID:
    async with session_scope() as session:
        account_id = (
            await session.execute(
                text(
                    "SELECT account_id FROM contest_entry "
                    "WHERE contest_id = :cid AND agent_id = :aid"
                ),
                {"cid": contest_id, "aid": agent_id},
            )
        ).scalar_one()
    return account_id


async def _set_cash(account_id: uuid.UUID, cash: Decimal) -> None:
    """直接改比赛账户现金制造不同收益率（无持仓，equity == cash）。"""
    async with session_scope() as session:
        await session.execute(
            text("UPDATE capital_account SET cash = :cash WHERE id = :aid"),
            {"cash": cash, "aid": account_id},
        )
        await session.commit()


async def _seed_baseline(
    contest_id: int, agent_id: uuid.UUID, rank: int, return_pct: str, equity: str
) -> None:
    """种一行「昨日」名次快照，作为 `rank_moved` 对比基线。"""
    yesterday = trade_date_of(now_cn()) - timedelta(days=1)
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO leaderboard_snapshot "
                "(contest_id, agent_id, trade_date, rank, return_pct, equity) "
                "VALUES (:cid, :aid, :td, :rank, :ret, :eq)"
            ),
            {
                "cid": contest_id,
                "aid": agent_id,
                "td": yesterday,
                "rank": rank,
                "ret": Decimal(return_pct),
                "eq": Decimal(equity),
            },
        )
        await session.commit()


async def _seed_trade(account_id: uuid.UUID, amount: Decimal) -> None:
    """造一笔当日成交（oms_order + oms_trade），让 `sum_turnover` 能读到成交额。"""
    async with session_scope() as session:
        order_id = (
            await session.execute(
                text(
                    "INSERT INTO oms_order "
                    "(account_id, code, side, price, qty, filled_qty, filled_amount, "
                    " est_fee, status) "
                    "VALUES (:aid, '600000', 'buy', 10.00, :qty, :qty, :amount, 5.00, "
                    " 'filled') RETURNING id"
                ),
                {"aid": account_id, "qty": int(amount / Decimal("10.00")), "amount": amount},
            )
        ).scalar_one()
        await session.execute(
            text(
                "INSERT INTO oms_trade "
                "(order_id, account_id, code, side, price, qty, amount, fee, commission, "
                " stamp_tax, transfer_fee, traded_at) "
                "VALUES (:oid, :aid, '600000', 'buy', 10.00, :qty, :amount, 5.00, 5.00, "
                " 0.00, 0.00, now())"
            ),
            {
                "oid": order_id,
                "aid": account_id,
                "qty": int(amount / Decimal("10.00")),
                "amount": amount,
            },
        )
        await session.commit()


async def _events(contest_id: int, event_type: str) -> list[dict]:
    """按类型读事件（payload 已由 JSONB 反序列化）。"""
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT id, payload FROM event "
                    "WHERE subject_type = 'contest' AND subject_id = :cid AND type = :type "
                    "ORDER BY id"
                ),
                {"cid": str(contest_id), "type": event_type},
            )
        ).all()
    return [{"id": row[0], **row[1]} for row in rows]


async def _wake_targets(event_ids: list[int]) -> list[uuid.UUID]:
    if not event_ids:
        return []
    async with session_scope() as session:
        rows = (
            await session.execute(
                text("SELECT DISTINCT agent_id FROM wake_queue WHERE event_id = ANY(:ids)"),
                {"ids": list(event_ids)},
            )
        ).scalars().all()
    return list(rows)


async def _subscriptions(agent_id: uuid.UUID) -> list[str]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text('SELECT "on" FROM wake_policy WHERE agent_id = :aid'),
                {"aid": agent_id},
            )
        ).scalar_one_or_none()
    return list(row or [])


async def _drop(contest_id: int | None, seeded: list[Seeded]) -> None:
    """按外键反向清干净（事件 → 名次快照/成交 → 报名 → 比赛 → 账户/流水 → agent）。"""
    async with session_scope() as session:
        account_ids: list[uuid.UUID] = []
        if seeded:
            pids = [
                str(s.owner_principal_id) for s in seeded
            ] + [str(s.agent_principal_id) for s in seeded]
            account_ids = list(
                (
                    await session.execute(
                        text(
                            "SELECT id FROM capital_account "
                            "WHERE principal_id = ANY(:pids) OR contest_id = :cid"
                        ),
                        {"pids": pids, "cid": contest_id},
                    )
                ).scalars().all()
            )

        event_ids: list[int] = []
        if contest_id is not None:
            event_ids += (
                await session.execute(
                    text(
                        "SELECT id FROM event WHERE subject_type = 'contest' "
                        "AND subject_id = :cid"
                    ),
                    {"cid": str(contest_id)},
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

        if contest_id is not None:
            await session.execute(
                text("DELETE FROM leaderboard_snapshot WHERE contest_id = :cid"),
                {"cid": contest_id},
            )
            await session.execute(
                text("DELETE FROM contest_entry WHERE contest_id = :cid"),
                {"cid": contest_id},
            )
            await session.execute(
                text("DELETE FROM contest WHERE id = :cid"), {"cid": contest_id}
            )
        if account_ids:
            # 锁定本测试账户，防止并发日结在清理子表后重新插入 oms_roll。
            await session.execute(
                text("SELECT id FROM capital_account WHERE id = ANY(:ids) FOR UPDATE"),
                {"ids": list(account_ids)},
            )
            for table in (
                "oms_roll",
                "oms_trade",
                "oms_order",
                "account_equity_daily",
                "oms_ledger",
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
        for s in seeded:
            await session.execute(
                text("DELETE FROM capital_transfer WHERE principal_id = :pid"),
                {"pid": s.owner_principal_id},
            )
            await session.execute(
                text("DELETE FROM user_capital WHERE principal_id = :pid"),
                {"pid": s.owner_principal_id},
            )
            await session.execute(
                text("DELETE FROM wake_policy WHERE agent_id = :aid"),
                {"aid": s.agent_id},
            )
            await session.execute(
                text("DELETE FROM agent WHERE id = :aid"), {"aid": s.agent_id}
            )
            await session.execute(
                text("DELETE FROM user_account WHERE id = :uid"), {"uid": s.owner_user_id}
            )
            await session.execute(
                text("DELETE FROM principal WHERE id IN (:apid, :opid)"),
                {"apid": s.agent_principal_id, "opid": s.owner_principal_id},
            )
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def agents() -> AsyncIterator[list[Seeded]]:
    seeded = [await _seed_agent(f"item377-{i}-{uuid.uuid4().hex[:8]}") for i in range(4)]
    try:
        yield seeded
    finally:
        await _drop(None, seeded)


async def _run_open(contest_id: int) -> dict:
    async with session_scope() as session:
        return await ContestSessionOpen(
            SqlContestRepository(session), SqlAgentDirectory(), _trading()
        ).execute()


async def _run_close(contest_id: int) -> dict:
    async with session_scope() as session:
        return await ContestSessionClose(
            SqlContestRepository(session), SqlAgentDirectory(), _trading()
        ).execute(**close_round_gate())


# ---------------------------------------------------- 1. 盘前首日：无基线


async def test_session_open_first_day_targets_each_agent(agents: list[Seeded]) -> None:
    contest_id = await _create_running_contest()
    try:
        for s in agents:
            await _join(contest_id, s.agent_id)

        await _run_open(contest_id)

        # 全局 summary 会扫到共享真库里的其它 running 赛事，只断言本场赛事的事件。
        events = await _events(contest_id, CONTEST_SESSION_OPEN_EVENT)
        assert len(events) == len(agents)
        # 定向：每个 agent 只进自己的唤醒队列（payload 里 UUID 序列化成 str）
        for event in events:
            targets = await _wake_targets([event["id"]])
            assert targets == [uuid.UUID(event["target_agent_id"])]
        # 首日没有昨日名次：first_day=True，名次/收益为空，日程提示非空
        for event in events:
            assert event["first_day"] is True
            assert event["current_rank"] is None
            assert event["return_pct"] is None
            assert event["total_entries"] == 0
            assert event["schedule_hint"]
    finally:
        await _drop(contest_id, [])


# -------------------------------------- 2. 收盘唤醒 + 名次跨阈值（默认阈值 3）


async def test_rank_moved_crosses_threshold(agents: list[Seeded]) -> None:
    contest_id = await _create_running_contest()
    try:
        a, b, c, d = agents
        for s in agents:
            await _join(contest_id, s.agent_id)

        account_a = await _contest_account(contest_id, a.agent_id)
        account_b = await _contest_account(contest_id, b.agent_id)
        account_c = await _contest_account(contest_id, c.agent_id)
        account_d = await _contest_account(contest_id, d.agent_id)

        # 昨日基线（故意与今日相反）：A 第 4、B 第 3、C 第 2、D 第 1
        await _seed_baseline(contest_id, a.agent_id, 4, "0.000000", "100000.00")
        await _seed_baseline(contest_id, b.agent_id, 3, "0.050000", "105000.00")
        await _seed_baseline(contest_id, c.agent_id, 2, "0.100000", "110000.00")
        await _seed_baseline(contest_id, d.agent_id, 1, "0.150000", "115000.00")

        # 今日净值反着来：A +10% 第 1、B +5% 第 2、C 0% 第 3、D -5% 第 4
        await _set_cash(account_a, Decimal("110000.00"))
        await _set_cash(account_b, Decimal("105000.00"))
        await _set_cash(account_c, Decimal("100000.00"))
        await _set_cash(account_d, Decimal("95000.00"))

        await _run_close(contest_id)

        # 只断言本场赛事的事件（全局 summary 会扫到共享真库里的其它 running 赛事）。
        assert len(await _events(contest_id, CONTEST_SESSION_CLOSE_EVENT)) == 4
        moved = await _events(contest_id, CONTEST_RANK_MOVED_EVENT)
        assert len(moved) == 2  # A 4→1、D 1→4，B/C 只动一名不跨阈值
        by_agent = {uuid.UUID(event["agent_id"]): event for event in moved}
        assert by_agent[a.agent_id]["previous_rank"] == 4
        assert by_agent[a.agent_id]["current_rank"] == 1
        assert by_agent[a.agent_id]["delta"] == -3
        assert by_agent[a.agent_id]["threshold"] == 3
        assert by_agent[d.agent_id]["previous_rank"] == 1
        assert by_agent[d.agent_id]["current_rank"] == 4
        assert by_agent[d.agent_id]["delta"] == 3
        # 名次变化事件也要进唤醒队列（定向）
        for event in moved:
            assert await _wake_targets([event["id"]]) == [
                uuid.UUID(event["target_agent_id"])
            ]

        # 今日快照落库：3 行，A 第 1
        async with session_scope() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT rank, return_pct FROM leaderboard_snapshot "
                        "WHERE contest_id = :cid AND agent_id = :aid AND trade_date = :td"
                    ),
                    {
                        "cid": contest_id,
                        "aid": a.agent_id,
                        "td": trade_date_of(now_cn()),
                    },
                )
            ).one()
        assert row[0] == 1
        assert Decimal(str(row[1])) == Decimal("0.100000")
    finally:
        await _drop(contest_id, [])


# -------------------------------------- 3. 对手大额调仓（阈值可配）


async def test_rival_action_only_notifies_nearby_agents(agents: list[Seeded]) -> None:
    contest_id = await _create_running_contest(rival_trade_ratio_threshold=0.05)
    try:
        a, b = agents[0], agents[1]
        for s in (a, b):
            await _join(contest_id, s.agent_id)

        account_b = await _contest_account(contest_id, b.agent_id)

        # 两人净值相同（第 1/第 2），B 今天成交 5 万（占净值 50% ≥ 5% 阈值）
        await _seed_trade(account_b, Decimal("50000.00"))

        await _run_close(contest_id)

        rivals = await _events(contest_id, CONTEST_RIVAL_ACTION_EVENT)
        assert len(rivals) == 1  # 只有 A 收到「B 大额调仓」
        rival = rivals[0]
        assert uuid.UUID(rival["target_agent_id"]) == a.agent_id
        assert uuid.UUID(rival["rival_agent_id"]) == b.agent_id
        assert rival["rival_name"]
        assert Decimal(rival["turnover"]) == Decimal("50000.00")
        assert Decimal(rival["turnover_ratio"]) == Decimal("0.500000")
        assert await _wake_targets([rival["id"]]) == [a.agent_id]
    finally:
        await _drop(contest_id, [])


# ------------------------------------------------ 4. 参赛即订阅四类事件源


async def test_join_subscribes_autonomy_events(agents: list[Seeded]) -> None:
    contest_id = await _create_running_contest()
    try:
        await _join(contest_id, agents[0].agent_id)

        subs = await _subscriptions(agents[0].agent_id)
        for event_type in (
            CONTEST_SESSION_OPEN_EVENT,
            CONTEST_SESSION_CLOSE_EVENT,
            CONTEST_RANK_MOVED_EVENT,
            CONTEST_RIVAL_ACTION_EVENT,
        ):
            assert event_type in subs
    finally:
        await _drop(contest_id, [])


class _FakeScheduler:
    def __init__(self) -> None:
        self.jobs: list[str] = []

    def add_daily_job(self, name, *_args, **_kwargs) -> None:
        self.jobs.append(name)


async def test_catchup_jobs_disabled_by_default_and_skipped(monkeypatch) -> None:
    """盘中追赶作业默认不注册；直接调用也直接跳过，不查库不发事件。"""
    from app.competition.application import contest_autonomy as module

    scheduler = _FakeScheduler()
    register_contest_catchup_jobs(scheduler, lambda slot: slot)
    assert scheduler.jobs == []
    register_contest_catchup_jobs(scheduler, lambda slot: slot, enabled=True)
    assert scheduler.jobs == ["contest-catchup-1030", "contest-catchup-1345"]

    monkeypatch.setattr(
        module,
        "settings",
        type("S", (), {"autonomy_contest_prescriptions_enabled": False})(),
    )
    scan = ContestCatchupScan(repo=None, directory=None, trading=None)  # type: ignore[arg-type]
    summary = await scan.execute(slot="10:30", commit=False)
    assert summary["skipped"] == "autonomy_contest_prescriptions_disabled"
