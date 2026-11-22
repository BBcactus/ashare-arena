"""孤儿行（agent 行已不存在）的清理口径（`docs/agent-bridge.md` §容错契约）。

要守住的口径：
1. **删除 agent 顺手清三张表**：`DeleteAgent` 与该 agent 的 `run_record` /
   `wake_queue` / `wake_policy` 同事务消失，且不碰别的 agent；顺序是「先断源再清积」，
   `wake_policy` 最后清。
2. **孤儿判据是「行不在了」，不是「软删了」**：软删 agent 的行还在，它的唤醒仍可能被
   listener 认领后自己走 `agent.deleted` 流程；三张表共用同一份 `NOT EXISTS` 判据。
3. **孤儿不拉响积压告警**：只扣 `wake_queue` 的孤儿（订阅/运行账不占队列）。
4. **`/wakes/reap` 加 `orphans`（按表）不动 `reaped`/`requeued` 语义**。

SQL 级验证用 sqlite 直接跑真实语句（`_purge_orphan_stmt()` / `_count_orphan_stmt()`）：
跨域不加外键，所以这里手工建一张只会被读 id 的 `agent` 表。
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, NamedTuple

import pytest
from sqlalchemy import create_engine, insert, select, text
from sqlalchemy.orm import Session

from app.identity.application.agents import DeleteAgent
from app.identity.domain.models import AgentStatus
from app.shared.events.application.wake import ReapOrphanWakes
from app.shared.events.domain.models import NewEvent
from app.shared.events.infrastructure.models import (
    RunRecord as RunRecordRow,
)
from app.shared.events.infrastructure.models import WakePolicy, WakeQueue
from app.shared.events.infrastructure.sql_store import (
    SqlEventStore,
    _count_orphan_stmt,
    _purge_agent_policy_stmt,
    _purge_agent_runs_stmt,
    _purge_agent_wakes_stmt,
    _purge_orphan_stmt,
)
from app.trading.infrastructure.selfcheck.event_stream import (
    EVENT_BACKLOG_WARN,
    evaluate_event_stream,
)
from tests.test_agent_lifecycle import FakeIdentityRepo

NOW = datetime(2026, 11, 22, 9, 30, tzinfo=UTC)


class _Run(NamedTuple):
    id: int
    agent_id: int
    session_id: str


class _Wake(NamedTuple):
    id: int
    agent_id: int
    attempts: int


class FakeWakeEvents:
    """`EventStorePort` 的唤醒/订阅切片：够 `DeleteAgent` + `ReapOrphanWakes` 用。"""

    def __init__(
        self,
        wakes: list[tuple[int, str]] | None = None,
        *,
        policies: list[int] | None = None,
        runs: list[int] | None = None,
    ) -> None:
        self.wakes = list(wakes or [])  # (agent_id, status)
        self.policies = list(policies or [])  # agent_id
        self.runs = list(runs or [])  # agent_id
        self.events: list[NewEvent] = []
        self.orphans: dict[str, int] = {
            "wake_queue": 0,
            "wake_policy": 0,
            "run_record": 0,
            "total": 0,
        }
        self.purge_calls: list[str] = []

    async def append(self, event: NewEvent):
        self.events.append(event)
        return object(), True

    async def purge_agent_runs(self, agent_id: int) -> int:
        self.purge_calls.append("run_record")
        before = len(self.runs)
        self.runs = [row for row in self.runs if row != agent_id]
        return before - len(self.runs)

    async def purge_agent_wakes(self, agent_id: int) -> int:
        self.purge_calls.append("wake_queue")
        before = len(self.wakes)
        self.wakes = [w for w in self.wakes if w[0] != agent_id]
        return before - len(self.wakes)

    async def purge_agent_policy(self, agent_id: int) -> int:
        self.purge_calls.append("wake_policy")
        before = len(self.policies)
        self.policies = [row for row in self.policies if row != agent_id]
        return before - len(self.policies)

    async def purge_orphan_wakes(self) -> dict[str, int]:
        purged = dict(self.orphans)
        self.orphans = {
            "wake_queue": 0,
            "wake_policy": 0,
            "run_record": 0,
            "total": 0,
        }
        return purged

    async def inspect_orphan_wakes(self) -> dict[str, int]:
        return dict(self.orphans)

    async def commit(self) -> None:
        self.commits = int(getattr(self, "commits", 0)) + 1


@pytest.mark.asyncio
async def test_delete_agent_purges_three_tables_in_order():
    repo = FakeIdentityRepo()
    repo.seed(agent_id=1)
    repo.seed(agent_id=2)
    events = FakeWakeEvents(
        [(1, "queued"), (1, "done"), (1, "dead"), (2, "queued")],
        policies=[1, 2],
        runs=[1, 1, 2],
    )

    deleted = await DeleteAgent(repo, events).execute(agent_id=1, now=NOW)

    assert deleted.status is AgentStatus.DISABLED
    # 三种状态一起清；另一个 agent 的行不动
    assert events.wakes == [(2, "queued")]
    assert events.policies == [2]
    assert events.runs == [2]
    # 先清运行账、再清队列、最后清订阅：清完 policy 就不会再长出新的 wake
    assert events.purge_calls == ["run_record", "wake_queue", "wake_policy"]
    assert repo.commits == 1


@pytest.mark.asyncio
async def test_delete_agent_is_idempotent_and_still_purges():
    repo = FakeIdentityRepo()
    repo.seed(agent_id=1)
    events = FakeWakeEvents([(1, "dead")], policies=[1], runs=[1])

    await DeleteAgent(repo, events).execute(agent_id=1, now=NOW)  # 第一次：软删 + 清
    # 历史残留（比如库还原后）
    events.wakes, events.policies, events.runs = [(1, "dead")], [1], [1]
    events.purge_calls.clear()
    await DeleteAgent(repo, events).execute(agent_id=1, now=NOW)  # 再删：不发事件，但仍清

    assert events.wakes == [] and events.policies == [] and events.runs == []
    assert events.purge_calls == ["run_record", "wake_queue", "wake_policy"]
    assert [e.type for e in events.events].count("agent.deleted") == 1


@pytest.fixture()
def sqlite_session(tmp_path):
    """真语句跑在 sqlite 上：只建判据/统计用到的列。

    `wake_policy` / `run_record` 的真实 DDL 带 PostgreSQL 的 `::jsonb` 默认值，sqlite
    建不出来——这里手写最小列；语句本身（`DELETE FROM wake_policy WHERE ...`）照跑。
    """
    engine = create_engine(f"sqlite:///{tmp_path / 'wake_orphans.db'}")
    WakeQueue.__table__.create(engine)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE agent (id BIGINT PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE wake_policy (agent_id BIGINT PRIMARY KEY)"))
        conn.execute(
            text(
                "CREATE TABLE run_record ("
                "id BIGINT PRIMARY KEY, agent_id BIGINT NOT NULL, "
                "session_id VARCHAR(128) NOT NULL)"
            )
        )
    session = Session(engine)
    yield session
    session.close()
    engine.dispose()


class _AsyncSessionAdapter:
    """把同步 sqlite `Session` 包成 `await execute(...)`，直接跑 `SqlEventStore` 的真语句。"""

    def __init__(self, session: Session) -> None:
        self._session = session

    async def execute(self, statement: Any):
        return self._session.execute(statement)


def _seed_wake(session: Session, wake_id: int, agent_id: int, status: str) -> None:
    session.execute(
        insert(WakeQueue).values(
            id=wake_id, agent_id=agent_id, event_id=wake_id, status=status, attempts=0
        )
    )


def _seed_policy(session: Session, agent_id: int) -> None:
    session.execute(insert(WakePolicy).values(agent_id=agent_id))


def _seed_run(session: Session, run_id: int, agent_id: int) -> None:
    session.execute(
        insert(RunRecordRow).values(
            id=run_id, agent_id=agent_id, session_id=f"wake:{run_id}"
        )
    )


def _wake_agents(session: Session) -> set[int]:
    return set(session.scalars(select(WakeQueue.agent_id)).all())


def _policy_agents(session: Session) -> set[int]:
    return set(session.scalars(select(WakePolicy.agent_id)).all())


def _run_agents(session: Session) -> set[int]:
    return set(session.scalars(select(RunRecordRow.agent_id)).all())


async def test_inspect_orphan_wakes_groups_by_table_with_total(sqlite_session: Session):
    session = sqlite_session
    # agent 1 正常、agent 2 软删（行还在）；3/4/5/6 的行真的没了 = 孤儿
    session.execute(text("INSERT INTO agent (id) VALUES (1), (2)"))
    _seed_wake(session, 1, 1, "queued")
    _seed_wake(session, 2, 2, "dead")
    _seed_wake(session, 3, 3, "done")  # 孤儿
    _seed_policy(session, 1)
    _seed_policy(session, 2)  # 软删 agent 的订阅：不删
    _seed_policy(session, 4)  # 孤儿
    _seed_policy(session, 5)  # 孤儿
    _seed_run(session, 1, 2)
    _seed_run(session, 2, 6)  # 孤儿
    session.flush()

    counts = await SqlEventStore(_AsyncSessionAdapter(session)).inspect_orphan_wakes()

    assert counts == {"wake_queue": 1, "wake_policy": 2, "run_record": 1, "total": 4}
    assert counts["total"] == sum(
        counts[table] for table in ("wake_queue", "wake_policy", "run_record")
    )


async def test_purge_orphan_wakes_deletes_only_orphans_in_three_tables(
    sqlite_session: Session,
):
    session = sqlite_session
    session.execute(text("INSERT INTO agent (id) VALUES (1), (2)"))
    _seed_wake(session, 1, 1, "queued")
    _seed_wake(session, 2, 2, "dead")
    _seed_wake(session, 3, 3, "queued")  # 孤儿
    _seed_policy(session, 1)
    _seed_policy(session, 2)
    _seed_policy(session, 4)  # 孤儿
    _seed_run(session, 1, 2)
    _seed_run(session, 2, 6)  # 孤儿
    session.flush()

    purged = await SqlEventStore(_AsyncSessionAdapter(session)).purge_orphan_wakes()

    assert purged == {"wake_queue": 1, "wake_policy": 1, "run_record": 1, "total": 3}
    # 正常行与软删 agent（行还在）的行原样保留
    assert _wake_agents(session) == {1, 2}
    assert _policy_agents(session) == {1, 2}
    assert _run_agents(session) == {2}


def test_orphan_predicate_is_shared_not_exists_for_three_tables(
    sqlite_session: Session,
):
    """口径守卫：三张表共用 `NOT EXISTS(agent)`，不是看 `status`/`deleted_at`。"""
    for model, agent_column in (
        (WakeQueue, WakeQueue.agent_id),
        (WakePolicy, WakePolicy.agent_id),
        (RunRecordRow, RunRecordRow.agent_id),
    ):
        compiled = str(
            _purge_orphan_stmt(model, agent_column).compile(
                compile_kwargs={"literal_binds": True}
            )
        )
        assert "NOT (EXISTS" in compiled or "NOT EXISTS" in compiled
        assert "FROM agent" in compiled
        assert "deleted_at" not in compiled
        assert "status" not in compiled
        # 计数与删除是同一份判据
        count_sql = str(
            _count_orphan_stmt(model, agent_column).compile(
                compile_kwargs={"literal_binds": True}
            )
        )
        assert count_sql.split("WHERE", 1)[1] == compiled.split("WHERE", 1)[1]


def test_purge_agent_wakes_statement_targets_one_agent(sqlite_session: Session):
    session = sqlite_session
    _seed_wake(session, 1, 7, "queued")
    _seed_wake(session, 2, 7, "dead")
    _seed_wake(session, 3, 8, "queued")
    session.flush()

    assert session.execute(_purge_agent_wakes_stmt(7)).rowcount == 2
    assert _wake_agents(session) == {8}


def test_purge_agent_policy_and_runs_target_one_agent(sqlite_session: Session):
    session = sqlite_session
    _seed_policy(session, 7)
    _seed_policy(session, 8)
    _seed_run(session, 1, 7)
    _seed_run(session, 2, 7)
    _seed_run(session, 3, 8)
    session.flush()

    assert session.execute(_purge_agent_policy_stmt(7)).rowcount == 1
    assert session.execute(_purge_agent_runs_stmt(7)).rowcount == 2
    assert _policy_agents(session) == {8}
    assert _run_agents(session) == {8}


@pytest.mark.asyncio
async def test_reap_orphan_wakes_returns_per_table_counts():
    events = FakeWakeEvents()
    events.orphans = {"wake_queue": 3, "wake_policy": 44, "run_record": 1, "total": 48}

    assert await ReapOrphanWakes(events).execute() == {
        "wake_queue": 3,
        "wake_policy": 44,
        "run_record": 1,
        "total": 48,
    }
    # 幂等：清完再跑就是 0
    assert await ReapOrphanWakes(events).execute() == {
        "wake_queue": 0,
        "wake_policy": 0,
        "run_record": 0,
        "total": 0,
    }


def test_backlog_judgement_excludes_orphan_wakes():
    # 100 条正常 + 50 条孤儿：正在跑的没有超阈值 → ok（孤儿不该拉响 warn）
    status, detail = evaluate_event_stream(
        backlog=EVENT_BACKLOG_WARN + 50, dead=3, orphan_wakes=50
    )
    assert status == "ok"
    assert "50 条唤醒" in detail and "POST /wakes/reap" in detail


def test_backlog_judgement_still_warns_when_real_backlog_high():
    status, detail = evaluate_event_stream(
        backlog=EVENT_BACKLOG_WARN + 1 + 50, dead=0, orphan_wakes=50
    )
    assert status == "warn"
    assert f"积压 {EVENT_BACKLOG_WARN + 1} 条" in detail


def test_orphan_policy_and_runs_do_not_change_backlog():
    """订阅/运行账的孤儿不占队列，积压判据只看 wake_queue。"""
    status, detail = evaluate_event_stream(
        backlog=EVENT_BACKLOG_WARN, dead=0, orphan_policy=44, orphan_runs=1
    )
    assert status == "ok"
    assert f"积压 {EVENT_BACKLOG_WARN} 条" in detail
    assert "44 条订阅" in detail and "1 条运行账" in detail
    assert "POST /wakes/reap" in detail


def test_backlog_judgement_without_orphans_is_unchanged():
    assert evaluate_event_stream(backlog=50, dead=0)[0] == "ok"
    assert evaluate_event_stream(backlog=EVENT_BACKLOG_WARN + 1, dead=0)[0] == "warn"
    # 孤儿比积压还多（脏数据）不该算出负积压
    assert evaluate_event_stream(backlog=10, dead=0, orphan_wakes=30)[1].startswith("积压 0 条")


@pytest.mark.asyncio
async def test_reap_route_adds_orphans_without_changing_existing_fields(
    monkeypatch: pytest.MonkeyPatch,
):
    from app.shared.events.api import routes as module

    class FakeReapTimeouts:
        def __init__(self, store: Any, *, timeout_seconds: int | None = None) -> None:
            pass

        async def execute(self):
            return [_Run(1, 5, "s-1")]

    class FakeReapStaleClaims:
        def __init__(self, store: Any) -> None:
            pass

        async def execute(self):
            return [_Wake(11, 5, 2), _Wake(12, 6, 1)]

    class FakeReapOrphanWakes:
        def __init__(self, store: Any) -> None:
            pass

        async def execute(self):
            return {"wake_queue": 4, "wake_policy": 44, "run_record": 1, "total": 49}

    class _NullScope:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(module, "ReapTimeouts", FakeReapTimeouts)
    monkeypatch.setattr(module, "ReapStaleClaims", FakeReapStaleClaims)
    monkeypatch.setattr(module, "ReapOrphanWakes", FakeReapOrphanWakes)
    monkeypatch.setattr(module, "SqlEventStore", lambda session: object())
    monkeypatch.setattr(module, "session_scope", lambda: _NullScope())

    result = await module.reap_timeouts(300)

    assert result["data"]["reaped"] == 1
    assert result["data"]["requeued"] == 2
    assert result["data"]["orphans"] == {
        "wake_queue": 4,
        "wake_policy": 44,
        "run_record": 1,
        "total": 49,
    }
