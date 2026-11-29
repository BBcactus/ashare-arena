"""跨场战绩聚合（`agent_record` 读侧）：SQL 聚合口径 + 用例编排。

写侧见 `tests/test_competition.py::test_settle_writes_agent_records_once`。
这里覆盖：
- AVG / COUNT FILTER 的结果（赢 / 输 / 爆仓 → 2/3、1/3）；
- 排序「胜率降 → 爆仓率升 → 平均收益降」；
- `win_rate IS NULL` 的过滤落在 SQL（退赛/无账户不进胜率分母）；
- 分页 `total` 是总数不是当页数；
- 详情 404 / 无战绩零值汇总；批量取 agent 名不 N+1。

SQL 用文件型 SQLite 执行真正的 `AVG` / `FILTER`（PostgreSQL 语法 SQLite 也支持），
不连 PostgreSQL；`SqlContestRepository` 只用到 session 的 execute/scalar，测试里同步执行。
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import create_engine, insert
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app.competition.application.contests import (
    GetAgentRecords,
    ListAgentRecordLeaderboard,
)
from app.competition.domain.models import AgentRecord, AgentRecordSummary
from app.competition.domain.ports import AgentBrief
from app.competition.infrastructure.models import AgentRecordRow
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.kernel.errors import InvalidArgument, NotFound
from tests.identity_fixtures import agent_uuid

# ---------------------------------------------------------------------------
# SQLite + 同步 session 适配：仓储只依赖 execute / scalar 两个方法
# ---------------------------------------------------------------------------


class _Scalars:
    def __init__(self, result) -> None:
        self._result = result

    def all(self):
        return self._result.scalars().all()


class _Result:
    def __init__(self, result) -> None:
        self._result = result

    def all(self):
        return self._result.all()

    def first(self):
        return self._result.first()

    def scalars(self):
        return _Scalars(self._result)


class _SyncSession:
    def __init__(self, session: Session) -> None:
        self.session = session

    async def execute(self, stmt):
        return _Result(self.session.execute(stmt))

    async def scalar(self, stmt):
        return self.session.scalar(stmt)


@pytest.fixture()
def store(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'agent_record.db'}")
    AgentRecordRow.__table__.create(engine)
    session = Session(engine)
    yield SqlContestRepository(_SyncSession(session)), session
    session.close()
    engine.dispose()


def _insert(
    session: Session,
    row_id: int,
    *,
    agent_id: int,
    contest_id: int,
    return_pct: str,
    rank: int,
    win_rate: str,
    bust_rate: str,
) -> None:
    session.execute(
        insert(AgentRecordRow).values(
            id=row_id,
            agent_id=agent_id,
            contest_id=contest_id,
            return_pct=Decimal(return_pct),
            rank=rank,
            win_rate=Decimal(win_rate),
            bust_rate=Decimal(bust_rate),
        )
    )


def _commit(session: Session) -> None:
    session.commit()


# ---------------------------------------------------------------------------
# 仓储：SQL 聚合
# ---------------------------------------------------------------------------


async def test_aggregate_win_rate_and_bust_rate(store):
    repo, session = store
    # agent 1：赢 / 赢 / 爆仓；agent 2：赢
    _insert(session, 1, agent_id=agent_uuid(1), contest_id=1, return_pct="0.2000", rank=1,
            win_rate="1.0000", bust_rate="0.0000")
    _insert(session, 2, agent_id=agent_uuid(1), contest_id=2, return_pct="0.1000", rank=2,
            win_rate="1.0000", bust_rate="0.0000")
    _insert(session, 3, agent_id=agent_uuid(1), contest_id=3, return_pct="-0.9500", rank=5,
            win_rate="0.0000", bust_rate="1.0000")
    _insert(session, 4, agent_id=agent_uuid(2), contest_id=1, return_pct="0.0500", rank=3,
            win_rate="1.0000", bust_rate="0.0000")
    _commit(session)

    rows, total = await repo.aggregate_agent_records(limit=50, offset=0)

    assert total == 2
    assert [row.agent_id for row in rows] == [agent_uuid(2), agent_uuid(1)]  # 胜率 1.0 排在前
    summary = rows[1]
    assert summary.contests == 3
    assert summary.wins == 2
    assert summary.busts == 1
    assert summary.win_rate.quantize(Decimal("0.0001")) == Decimal("0.6667")
    assert summary.bust_rate.quantize(Decimal("0.0001")) == Decimal("0.3333")
    assert summary.avg_return_pct.quantize(Decimal("0.0001")) == Decimal("-0.2167")
    assert summary.best_rank == 1

    payload = summary.to_payload()
    assert payload["win_rate"] == "0.6667"
    assert payload["bust_rate"] == "0.3333"
    assert payload["avg_return_pct"] == "-0.2167"


async def test_aggregate_orders_by_bust_then_return(store):
    repo, session = store
    # 胜率全为 1.0：先按爆仓率升序，再按平均收益降序
    _insert(session, 1, agent_id=agent_uuid(1), contest_id=1, return_pct="0.1000", rank=3,
            win_rate="1.0000", bust_rate="0.0000")
    _insert(session, 2, agent_id=agent_uuid(2), contest_id=2, return_pct="0.2000", rank=2,
            win_rate="1.0000", bust_rate="0.0000")
    _insert(session, 3, agent_id=agent_uuid(3), contest_id=3, return_pct="0.5000", rank=1,
            win_rate="1.0000", bust_rate="1.0000")
    _insert(session, 4, agent_id=agent_uuid(4), contest_id=4, return_pct="0.9000", rank=1,
            win_rate="0.5000", bust_rate="0.0000")
    _commit(session)

    rows, _ = await repo.aggregate_agent_records(limit=50, offset=0)

    # a2(收益 .2) → a1(收益 .1) → a3(爆仓) → a4(胜率低)
    assert [row.agent_id for row in rows] == [agent_uuid(i) for i in (2, 1, 3, 4)]


async def test_aggregate_filters_null_win_rate_in_sql(store):
    """`win_rate IS NULL` 必须在 SQL 过滤：退赛/无账户的场次不能进胜率分母。

    表上 `win_rate` 目前是 NOT NULL（迁移 20261124_record01），写入侧也不会落 NULL 行，
    所以这里断言编译后的 WHERE，而不是造一条 NULL 行（那会和表约束冲突）。
    """
    _, session = store
    _insert(session, 1, agent_id=agent_uuid(1), contest_id=1, return_pct="0.1000", rank=1,
            win_rate="1.0000", bust_rate="0.0000")
    _commit(session)

    captured: list = []

    class FakeSession:
        async def execute(self, stmt):
            captured.append(stmt)

            class Empty:
                def all(self):
                    return []

            return Empty()

        async def scalar(self, stmt):
            captured.append(stmt)
            return 0

    await SqlContestRepository(FakeSession()).aggregate_agent_records(limit=50, offset=0)

    sql = [str(stmt.compile(dialect=postgresql.dialect())) for stmt in captured]
    assert any("win_rate IS NOT NULL" in text for text in sql)
    assert any("count(distinct(agent_record.agent_id))" in text for text in sql)
    assert any("FILTER (WHERE" in text for text in sql)


async def test_aggregate_pagination_total_is_not_page_size(store):
    repo, session = store
    for agent_id in (1, 2, 3):
        _insert(session, agent_id, agent_id=agent_uuid(agent_id), contest_id=1,
                return_pct="0.1000", rank=agent_id,
                win_rate="1.0000", bust_rate="0.0000")
    _commit(session)

    page, total = await repo.aggregate_agent_records(limit=2, offset=0)
    assert total == 3
    assert len(page) == 2

    last, total = await repo.aggregate_agent_records(limit=2, offset=2)
    assert total == 3
    assert [row.agent_id for row in last] == [agent_uuid(3)]


async def test_list_agent_records_newest_contest_first(store):
    repo, session = store
    _insert(session, 1, agent_id=agent_uuid(7), contest_id=10, return_pct="0.1000", rank=1,
            win_rate="1.0000", bust_rate="0.0000")
    _insert(session, 2, agent_id=agent_uuid(7), contest_id=12, return_pct="-0.1000", rank=4,
            win_rate="0.0000", bust_rate="0.0000")
    _insert(session, 3, agent_id=agent_uuid(8), contest_id=11, return_pct="0.0000", rank=2,
            win_rate="0.0000", bust_rate="0.0000")
    _commit(session)

    records, total = await repo.list_agent_records(agent_id=agent_uuid(7), limit=50, offset=0)

    assert total == 2
    assert [record.contest_id for record in records] == [12, 10]
    assert all(isinstance(record, AgentRecord) for record in records)


async def test_agent_record_summary_none_when_no_rows(store):
    repo, _ = store
    assert await repo.agent_record_summary(999) is None


# ---------------------------------------------------------------------------
# 用例：编排 / 404 / 零值 / 批量取名
# ---------------------------------------------------------------------------


class FakeRecordRepo:
    def __init__(
        self,
        *,
        summaries: list[AgentRecordSummary] | None = None,
        total: int = 0,
        records: list[AgentRecord] | None = None,
        single: AgentRecordSummary | None = None,
    ) -> None:
        self.summaries = summaries or []
        self.total = total
        self.records = records or []
        self.single = single
        self.aggregate_calls = 0
        self.list_calls = 0

    async def aggregate_agent_records(self, *, limit, offset):
        self.aggregate_calls += 1
        return self.summaries, self.total

    async def agent_record_summary(self, agent_id):
        return self.single

    async def list_agent_records(self, *, agent_id, limit, offset):
        self.list_calls += 1
        return self.records, self.total


class FakeDirectory:
    def __init__(self, agents: dict[int, AgentBrief] | None = None) -> None:
        self.agents = agents or {}
        self.many_calls: list[list[int]] = []
        self.agent_calls: list[int] = []

    async def agent(self, agent_id):
        self.agent_calls.append(agent_id)
        return self.agents.get(agent_id)

    async def get_many(self, agent_ids):
        self.many_calls.append(list(agent_ids))
        return {i: self.agents[i] for i in agent_ids if i in self.agents}


def _brief(agent_id: int, name: str) -> AgentBrief:
    return AgentBrief(
        agent_id=agent_id, name=name, role="趋势跟随", principal_id=1, status="active"
    )


def _summary(agent_id: int, *, win_rate: str, bust_rate: str, avg: str, rank: int, contests=1):
    return AgentRecordSummary(
        agent_id=agent_id,
        contests=contests,
        wins=int(Decimal(win_rate) * contests),
        busts=int(Decimal(bust_rate) * contests),
        avg_return_pct=Decimal(avg),
        win_rate=Decimal(win_rate),
        bust_rate=Decimal(bust_rate),
        best_rank=rank,
    )


async def test_leaderboard_fetches_names_in_one_batch():
    summaries = [
        _summary(1, win_rate="1.0000", bust_rate="0.0000", avg="0.2000", rank=1),
        _summary(2, win_rate="0.5000", bust_rate="0.0000", avg="0.1000", rank=2),
    ]
    directory = FakeDirectory({1: _brief(1, "甲"), 2: _brief(2, "乙")})
    result = await ListAgentRecordLeaderboard(FakeRecordRepo(summaries=summaries, total=2),
                                              directory).execute()

    assert directory.many_calls == [[1, 2]]
    assert directory.agent_calls == []  # 没有逐行查
    items = result.fact["items"]
    assert [item["agent_name"] for item in items] == ["甲", "乙"]
    assert [item["rank"] for item in items] == [1, 2]
    assert result.fact["total"] == 2


async def test_leaderboard_marks_missing_agent_and_skips_name():
    summaries = [_summary(9, win_rate="1.0000", bust_rate="0.0000", avg="0.1", rank=1)]
    result = await ListAgentRecordLeaderboard(
        FakeRecordRepo(summaries=summaries, total=1), FakeDirectory()
    ).execute()

    item = result.fact["items"][0]
    assert item["agent_name"] is None
    assert result.fact["gaps"] == ["agent:9.missing"]


async def test_leaderboard_validates_limit():
    with pytest.raises(InvalidArgument):
        await ListAgentRecordLeaderboard(FakeRecordRepo(), FakeDirectory()).execute(limit=201)


async def test_detail_without_records_returns_zero_summary():
    directory = FakeDirectory({5: _brief(5, "丙")})
    result = await GetAgentRecords(FakeRecordRepo(), directory).execute(agent_id=5)

    assert result.fact["agent_name"] == "丙"
    assert result.fact["items"] == []
    assert result.fact["total"] == 0
    assert result.fact["summary"] == {
        "agent_id": 5,
        "contests": 0,
        "wins": 0,
        "busts": 0,
        "avg_return_pct": "0.0000",
        "win_rate": "0.0000",
        "bust_rate": "0.0000",
        "best_rank": None,
    }


async def test_detail_unknown_agent_is_404():
    with pytest.raises(NotFound) as raised:
        await GetAgentRecords(FakeRecordRepo(), FakeDirectory()).execute(agent_id=404)
    assert raised.value.code == "agent.not_found"


async def test_detail_returns_records_and_summary():
    record = AgentRecord(
        agent_id=5,
        contest_id=9,
        return_pct=Decimal("0.3000"),
        rank=1,
        win_rate=Decimal("1.0000"),
        bust_rate=Decimal("0.0000"),
    )
    summary = _summary(5, win_rate="1.0000", bust_rate="0.0000", avg="0.3000", rank=1)
    result = await GetAgentRecords(
        FakeRecordRepo(records=[record], total=1, single=summary),
        FakeDirectory({5: _brief(5, "丙")}),
    ).execute(agent_id=5)

    assert result.fact["total"] == 1
    assert result.fact["items"][0]["contest_id"] == 9
    assert result.fact["summary"]["win_rate"] == "1.0000"


async def test_identity_get_agents_uses_single_query():
    """批量取 agent 名只发一条 SQL（无 N+1）。"""

    class FakeSession:
        def __init__(self) -> None:
            self.statements: list = []

        async def execute(self, stmt):
            self.statements.append(stmt)

            class Scalars:
                def all(self):
                    return []

            class Result:
                def scalars(self):
                    return Scalars()

            return Result()

    session = FakeSession()
    found = await SqlIdentityRepository(session).get_agents([1, 2, 2])

    assert found == {}
    assert len(session.statements) == 1
    sql = str(session.statements[0].compile(dialect=postgresql.dialect()))
    assert "agent.id IN" in sql