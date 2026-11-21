"""竞技领域（大赛）单测：赛制参数 / 报名 / 排行榜。

盯着三条不可退让的规则：
1. 赛制**参数化**：缺省值来自 contest-config，非法值直接拒；
2. 报名是**幂等的唯一约束**：每场每 agent 一条，状态不对（审批/邀请/已结束）不许进；
3. 排行榜**数字归工具**：收益率、爆仓、奖金都算好；账户或行情缺失写 gap，不当 0。
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.competition.application.contests import (
    CreateContest,
    GetContest,
    GetLeaderboard,
    JoinContest,
    ListContests,
    SettleContest,
)
from app.competition.domain.models import (
    DEFAULT_PARAMS,
    Contest,
    ContestEntry,
    ContestStatus,
    Duration,
    Eligibility,
    EntryStatus,
)
from app.competition.domain.ports import AccountSnapshot, AgentBrief
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument, NotFound


class FakeContestRepo:
    def __init__(self) -> None:
        self.contests: dict[int, Contest] = {}
        self.entries: dict[int, ContestEntry] = {}
        self._next = 1
        self.commits = 0
        self.emitted: list[NewEvent] = []

    async def create_contest(self, contest: Contest) -> Contest:
        contest.id = self._next
        self._next += 1
        self.contests[contest.id] = contest
        return contest

    async def get_contest(self, contest_id: int) -> Contest | None:
        return self.contests.get(contest_id)

    async def list_contests(
        self, status: ContestStatus | str | None = None, limit: int = 50
    ) -> list[Contest]:
        rows = list(self.contests.values())
        if status is not None:
            raw = status.value if isinstance(status, ContestStatus) else str(status)
            rows = [row for row in rows if row.status.value == raw]
        return rows[:limit]

    async def save_contest(self, contest: Contest) -> None:
        if contest.id is not None:
            self.contests[contest.id] = contest

    async def create_entry(self, entry: ContestEntry) -> ContestEntry:
        entry.id = self._next
        self._next += 1
        self.entries[entry.id] = entry
        return entry

    async def get_entry(self, contest_id: int, agent_id: int) -> ContestEntry | None:
        for entry in self.entries.values():
            if entry.contest_id == contest_id and entry.agent_id == agent_id:
                return entry
        return None

    async def list_entries(self, contest_id: int) -> list[ContestEntry]:
        return [e for e in self.entries.values() if e.contest_id == contest_id]

    async def count_entries(self, contest_id: int) -> int:
        return len(await self.list_entries(contest_id))

    async def save_entry(self, entry: ContestEntry) -> None:
        if entry.id is not None:
            self.entries[entry.id] = entry

    async def emit(self, event: NewEvent) -> bool:
        self.emitted.append(event)
        return True

    async def commit(self) -> None:
        self.commits += 1


class FakeDirectory:
    def __init__(self, agents: dict[int, AgentBrief] | None = None) -> None:
        self.agents = agents or {
            1: AgentBrief(agent_id=1, name="alpha", role="aggressive", principal_id=11, status="active"),
            2: AgentBrief(agent_id=2, name="beta", role="steady", principal_id=12, status="active"),
            3: AgentBrief(agent_id=3, name="gamma", role="steady", principal_id=13, status="paused"),
        }

    async def agent(self, agent_id: int) -> AgentBrief | None:
        return self.agents.get(agent_id)


class FakeTrading:
    def __init__(self, snapshots: dict[int, AccountSnapshot] | None = None) -> None:
        self.snapshots = snapshots or {}
        self.created: list[tuple[int, Decimal]] = []
        self.cash: dict[int, Decimal] = {}
        self.charged: list[tuple[int, Decimal, str]] = []
        self.credited: list[tuple[int, Decimal, str]] = []
        self._account_by_principal: dict[int, int] = {}

    async def charge(self, account_id: int, amount, *, note: str = "") -> bool:
        self.cash.setdefault(account_id, Decimal(100000000))
        if self.cash.get(account_id, Decimal(0)) < amount:
            return False
        self.cash[account_id] = self.cash.get(account_id, Decimal(0)) - amount
        self.charged.append((account_id, amount, note))
        return True

    async def credit(self, account_id: int, amount, *, note: str = "") -> bool:
        if account_id not in self.snapshots and account_id not in self.cash:
            self.cash.setdefault(account_id, Decimal(0))
        self.cash[account_id] = self.cash.get(account_id, Decimal(0)) + amount
        self.credited.append((account_id, amount, note))
        return True

    async def ensure_account(
        self, principal_id: int, initial_capital: Decimal, *, agent_id: int | None = None
    ) -> int:
        if principal_id in self._account_by_principal:
            return self._account_by_principal[principal_id]
        account_id = 100 + principal_id
        self.created.append((principal_id, initial_capital))
        self._account_by_principal[principal_id] = account_id
        self.snapshots.setdefault(
            account_id,
            AccountSnapshot(
                account_id=account_id,
                initial_capital=initial_capital,
                cash=initial_capital,
                market_value=Decimal("0.00"),
                equity=initial_capital,
                positions=0,
                trades=0,
            ),
        )
        return account_id

    async def snapshot(self, account_id: int) -> AccountSnapshot | None:
        return self.snapshots.get(account_id)


async def _make_contest(repo: FakeContestRepo, **kwargs: Any) -> dict:
    body: dict[str, Any] = {
        "name": "秋季赛",
        "start_date": date.today(),
        "duration": Duration.SPRINT_30,
        "initial_capital": Decimal("100000.00"),
    }
    body.update(kwargs)
    return await CreateContest(repo).execute(**body)


# ---------------------------------------------------------------- 赛制参数


async def test_create_contest_derives_end_date_and_merges_params() -> None:
    repo = FakeContestRepo()
    payload = await _make_contest(repo, params={"max_position_pct": 0.35})

    assert payload["end_date"] == (date.today() + timedelta(days=30)).isoformat()
    assert payload["status"] == ContestStatus.RUNNING.value
    assert payload["params"]["max_position_pct"] == 0.35
    assert payload["params"]["bust_threshold"] == DEFAULT_PARAMS["bust_threshold"]
    assert repo.commits == 1


async def test_create_contest_rejects_bad_prize_split() -> None:
    repo = FakeContestRepo()
    with pytest.raises(InvalidArgument, match="奖金分配比例"):
        await _make_contest(repo, prize_split=[0.7, 0.6])


async def test_contest_phase_and_prize_for() -> None:
    today = date(2026, 11, 20)
    contest = Contest(
        id=1,
        name="赛",
        start_date=date(2026, 12, 1),
        end_date=date(2027, 1, 1),
        prize_pool=Decimal("100000.00"),
    )
    assert contest.phase(today) is ContestStatus.PENDING
    assert contest.phase(date(2026, 12, 5)) is ContestStatus.RUNNING
    assert contest.phase(date(2027, 2, 1)) is ContestStatus.FINISHED
    assert contest.prize_for(1, Decimal("100000.00")) == Decimal("50000.00")
    assert contest.prize_for(3, Decimal("100000.00")) == Decimal("20000.00")
    assert contest.prize_for(4, Decimal("100000.00")) == Decimal("0.00")


async def test_list_and_get_contest() -> None:
    repo = FakeContestRepo()
    created = await _make_contest(repo)
    await JoinContest(repo, FakeDirectory(), FakeTrading()).execute(
        contest_id=created["id"], agent_id=1
    )

    items = await ListContests(repo).execute()
    assert items[0]["entries"] == 1
    detail = await GetContest(repo).execute(created["id"])
    assert detail["name"] == "秋季赛"

    with pytest.raises(InvalidArgument, match="limit"):
        await ListContests(repo).execute(limit=0)
    with pytest.raises(NotFound):
        await GetContest(repo).execute(999)


# ---------------------------------------------------------------- 报名


async def test_join_opens_account_and_bumps_prize_pool() -> None:
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("2000.00"))
    join = JoinContest(repo, FakeDirectory(), trading)

    entry = await join.execute(contest_id=created["id"], agent_id=1)
    assert entry["agent_id"] == 1
    assert entry["account_id"] == 111
    assert trading.created == [(11, Decimal("100000.00"))]
    assert repo.contests[created["id"]].prize_pool == Decimal("2000.00")

    with pytest.raises(Conflict, match="已报名"):
        await join.execute(contest_id=created["id"], agent_id=1)


async def test_join_rejects_when_eligibility_or_status_blocks() -> None:
    repo = FakeContestRepo()
    trading = FakeTrading()
    approval = await _make_contest(repo, eligibility=Eligibility.APPROVAL)
    invite = await _make_contest(repo, eligibility=Eligibility.INVITE)
    opened = await _make_contest(repo)
    join = JoinContest(repo, FakeDirectory(), trading)

    with pytest.raises(Forbidden, match="审批"):
        await join.execute(contest_id=approval["id"], agent_id=1)
    with pytest.raises(Forbidden, match="邀请制"):
        await join.execute(contest_id=invite["id"], agent_id=1)
    with pytest.raises(Forbidden, match="paused"):
        await join.execute(contest_id=opened["id"], agent_id=3)
    with pytest.raises(NotFound, match="agent"):
        await join.execute(contest_id=opened["id"], agent_id=99)


async def test_join_rejects_finished_contest() -> None:
    repo = FakeContestRepo()
    finished = await _make_contest(
        repo,
        start_date=date.today() - timedelta(days=10),
        end_date=date.today() - timedelta(days=1),
    )
    with pytest.raises(Conflict, match="已结束"):
        await JoinContest(repo, FakeDirectory(), FakeTrading()).execute(
            contest_id=finished["id"], agent_id=1
        )


# ---------------------------------------------------------------- 排行榜


async def test_leaderboard_ranks_by_return_and_flags_bust() -> None:
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, prize_pool=Decimal("90000.00"))
    join = JoinContest(repo, FakeDirectory(), trading)
    for agent_id in (1, 2):
        await join.execute(contest_id=created["id"], agent_id=agent_id)

    trading.snapshots[111] = AccountSnapshot(
        account_id=111,
        initial_capital=Decimal("100000.00"),
        cash=Decimal("20000.00"),
        market_value=Decimal("100000.00"),
        equity=Decimal("120000.00"),
        positions=2,
        trades=3,
    )
    trading.snapshots[112] = AccountSnapshot(
        account_id=112,
        initial_capital=Decimal("100000.00"),
        cash=Decimal("5000.00"),
        market_value=Decimal("4000.00"),
        equity=Decimal("9000.00"),
        positions=1,
        trades=1,
        gaps=("600000:quote.missing",),
    )

    result = await GetLeaderboard(repo, FakeDirectory(), trading).execute(
        contest_id=created["id"]
    )
    fact = result.fact
    assert [row["agent_name"] for row in fact["items"]] == ["alpha", "beta"]
    assert fact["items"][0]["rank"] == 1
    assert fact["items"][0]["return_pct"] == "0.200000"
    assert fact["items"][0]["prize"] == "55000.00"  # 奖金池 90000 + 2×10000 报名费，第一 50%
    assert fact["items"][1]["bust"] is True
    assert fact["items"][1]["status"] == EntryStatus.ELIMINATED.value
    assert "600000:quote.missing" in fact["gaps"]
    assert result.ok is True


async def test_leaderboard_reports_missing_account_as_gap() -> None:
    repo = FakeContestRepo()
    created = await _make_contest(repo)
    await repo.create_entry(
        ContestEntry(id=None, contest_id=created["id"], agent_id=1, account_id=None)
    )

    result = await GetLeaderboard(repo, FakeDirectory(), FakeTrading()).execute(
        contest_id=created["id"]
    )
    row = result.fact["items"][0]
    assert row["equity"] is None
    assert row["rank"] == 1
    assert "agent:1.account.missing" in result.fact["gaps"]

    with pytest.raises(NotFound):
        await GetLeaderboard(repo, FakeDirectory(), FakeTrading()).execute(contest_id=999)


async def test_join_charges_entry_fee_and_rejects_when_short() -> None:
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("2000.00"))
    join = JoinContest(repo, FakeDirectory(), trading)

    await join.execute(contest_id=created["id"], agent_id=1)
    assert trading.charged == [(111, Decimal("2000.00"), f"contest:{created['id']}:entry")]

    broke = FakeTrading()
    broke.cash[112] = Decimal("10.00")
    with pytest.raises(Conflict, match="报名费"):
        await JoinContest(repo, FakeDirectory(), broke).execute(
            contest_id=created["id"], agent_id=2
        )
    assert repo.contests[created["id"]].prize_pool == Decimal("2000.00")  # 失败不动奖金池


async def test_settle_pays_prizes_eliminates_bust_and_finishes() -> None:
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=2)
    repo.contests[cid].prize_pool = Decimal("1000.00")
    # agent 1 赚钱、agent 2 爆仓
    trading.snapshots[111] = AccountSnapshot(
        account_id=111, initial_capital=Decimal("100000.00"), cash=Decimal("120000.00"),
        market_value=Decimal(0), equity=Decimal("120000.00"), positions=0, trades=1,
    )
    trading.snapshots[112] = AccountSnapshot(
        account_id=112, initial_capital=Decimal("100000.00"), cash=Decimal("5000.00"),
        market_value=Decimal(0), equity=Decimal("5000.00"), positions=0, trades=1,
    )

    result = await SettleContest(repo, FakeDirectory(), trading).execute(contest_id=cid)

    assert result["status"] == "finished"
    assert [p["agent_id"] for p in result["paid"]] == [1]
    assert Decimal(result["paid"][0]["prize"]) == Decimal("500.00")  # 第一名 50%
    assert result["eliminated"][0]["agent_id"] == 2
    busted = next(e for e in repo.entries.values() if e.agent_id == 2)
    assert busted.status.value == "eliminated"
    assert repo.contests[cid].status.value == "finished"


async def test_settle_is_idempotent_and_emits_events_once() -> None:
    """重复 settle 不得二次发奖；淘汰/结束事件各发一次（dedupe_key 可审计）。"""
    repo = FakeContestRepo()
    trading = FakeTrading()
    created = await _make_contest(repo, entry_fee=Decimal("0.00"))
    cid = created["id"]
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=1)
    await JoinContest(repo, FakeDirectory(), trading).execute(contest_id=cid, agent_id=2)
    repo.contests[cid].prize_pool = Decimal("1000.00")
    trading.snapshots[111] = AccountSnapshot(
        account_id=111, initial_capital=Decimal("100000.00"), cash=Decimal("120000.00"),
        market_value=Decimal(0), equity=Decimal("120000.00"), positions=0, trades=1,
    )
    trading.snapshots[112] = AccountSnapshot(
        account_id=112, initial_capital=Decimal("100000.00"), cash=Decimal("5000.00"),
        market_value=Decimal(0), equity=Decimal("5000.00"), positions=0, trades=1,
    )

    first = await SettleContest(repo, FakeDirectory(), trading).execute(contest_id=cid)
    assert first["already_settled"] is False
    assert repo.contests[cid].settled_at is not None
    assert [p["agent_id"] for p in first["paid"]] == [1]
    assert len(trading.credited) == 1

    second = await SettleContest(repo, FakeDirectory(), trading).execute(contest_id=cid)

    assert second["already_settled"] is True
    assert second["paid"] == [] and second["eliminated"] == []
    assert len(trading.credited) == 1  # 没有第二次入账
    kinds = [event.type for event in repo.emitted]
    assert kinds.count("contest.finished") == 1
    assert kinds.count("contest.eliminated") == 1
    assert {event.dedupe_key for event in repo.emitted} == {
        f"elim:{cid}:2",
        f"contest:{cid}:finished",
    }


async def test_settle_rejects_unknown_contest() -> None:
    from app.competition.application.contests import SettleContest

    with pytest.raises(NotFound):
        await SettleContest(FakeContestRepo(), FakeDirectory(), FakeTrading()).execute(
            contest_id=999
        )
