"""孤儿唤醒（agent 行已不存在）的清理口径（`docs/agent-bridge.md` §容错契约）。

要守住的口径：
1. **删除 agent 顺手清队列**：`DeleteAgent` 与该 agent 的 `wake_queue` 行同事务消失
   （所有状态，不只是 queued），且不碰别的 agent；
2. **孤儿判据是「行不在了」，不是「软删了」**：软删 agent（`status='disabled'` / 未来
   `deleted_at` 非空）的唤醒仍可能被 listener 认领后自己走 `agent.deleted` 流程；
3. **孤儿不拉响积压告警**：总积压扣掉孤儿后仍超阈值才 warn；
4. **`/wakes/reap` 加 `orphans` 不动 `reaped`/`requeued` 语义**。

SQL 级验证用 sqlite 直接跑真实语句（`_purge_orphan_wakes_stmt()`）：跨域不加外键，
所以这里手工建一张只会被读 id 的 `agent` 表。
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
from app.shared.events.domain.models import NewEvent, OrphanWakes
from app.shared.events.infrastructure.models import WakeQueue
from app.shared.events.infrastructure.sql_store import (
    _purge_agent_wakes_stmt,
    _purge_orphan_wakes_stmt,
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
    """`EventStorePort` 的唤醒队列切片：够 `DeleteAgent` + `ReapOrphanWakes` 用。"""

    def __init__(self, wakes: list[tuple[int, str]] | None = None) -> None:
        self.wakes = list(wakes or [])  # (agent_id, status)
        self.events: list[NewEvent] = []
        self.orphans = 0

    async def append(self, event: NewEvent):
        self.events.append(event)
        return object(), True

    async def purge_agent_wakes(self, agent_id: int) -> int:
        before = len(self.wakes)
        self.wakes = [w for w in self.wakes if w[0] != agent_id]
        return before - len(self.wakes)

    async def purge_orphan_wakes(self) -> int:
        purged, self.orphans = self.orphans, 0
        return purged

    async def inspect_orphan_wakes(self, *, top_agents: int = 10) -> OrphanWakes:
        return OrphanWakes(total=self.orphans, by_status={"queued": self.orphans}, agent_ids=[])

    async def commit(self) -> None:
        self.commits = int(getattr(self, "commits", 0)) + 1


@pytest.mark.asyncio
async def test_delete_agent_purges_wake_queue_in_every_status():
    repo = FakeIdentityRepo()
    repo.seed(agent_id=1)
    repo.seed(agent_id=2)
    events = FakeWakeEvents([(1, "queued"), (1, "done"), (1, "dead"), (2, "queued")])

    deleted = await DeleteAgent(repo, events).execute(agent_id=1, now=NOW)

    assert deleted.status is AgentStatus.DISABLED
    # 三种状态一起清；另一个 agent 的唤醒不动
    assert events.wakes == [(2, "queued")]
    assert repo.commits == 1


@pytest.mark.asyncio
async def test_delete_agent_is_idempotent_and_still_purges():
    repo = FakeIdentityRepo()
    repo.seed(agent_id=1)
    events = FakeWakeEvents([(1, "dead")])

    await DeleteAgent(repo, events).execute(agent_id=1, now=NOW)  # 第一次：软删 + 清
    events.wakes = [(1, "dead")]  # 历史残留（比如库还原后）
    await DeleteAgent(repo, events).execute(agent_id=1, now=NOW)  # 再删：不发事件，但仍清

    assert events.wakes == []
    assert [e.type for e in events.events].count("agent.deleted") == 1


@pytest.fixture()
def sqlite_session(tmp_path):
    """真语句跑在 sqlite 上：`wake_queue` 用真实 DDL，`agent` 只建被判据读的 id 列。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'wake_orphans.db'}")
    WakeQueue.__table__.create(engine)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE agent (id BIGINT PRIMARY KEY)"))
    session = Session(engine)
    yield session
    session.close()
    engine.dispose()


def _seed_wake(session: Session, wake_id: int, agent_id: int, status: str) -> None:
    session.execute(
        insert(WakeQueue).values(
            id=wake_id, agent_id=agent_id, event_id=wake_id, status=status, attempts=0
        )
    )


def _agent_ids(session: Session) -> set[int]:
    return set(session.scalars(select(WakeQueue.agent_id)).all())


def test_purge_orphan_wakes_keeps_soft_deleted_agents(sqlite_session: Session):
    session = sqlite_session
    # agent 1 正常、agent 2 软删（行还在）、agent 3/4 的行真的没了 = 孤儿
    session.execute(text("INSERT INTO agent (id) VALUES (1), (2)"))
    _seed_wake(session, 1, 1, "queued")
    _seed_wake(session, 2, 2, "dead")  # 软删 agent 的 dead 行：不删
    _seed_wake(session, 3, 3, "queued")  # 孤儿
    _seed_wake(session, 4, 4, "done")  # 孤儿
    session.flush()

    result = session.execute(_purge_orphan_wakes_stmt())

    assert result.rowcount == 2
    assert _agent_ids(session) == {1, 2}


def test_orphan_where_is_not_exists_not_status_filter(sqlite_session: Session):
    """口径守卫：判据是 `NOT EXISTS(agent)`，不是看 `status`/`deleted_at`。"""
    compiled = str(_purge_orphan_wakes_stmt().compile(compile_kwargs={"literal_binds": True}))
    assert "NOT (EXISTS" in compiled or "NOT EXISTS" in compiled
    assert "FROM agent" in compiled
    assert "deleted_at" not in compiled
    assert "status" not in compiled


def test_purge_agent_wakes_statement_targets_one_agent(sqlite_session: Session):
    session = sqlite_session
    _seed_wake(session, 1, 7, "queued")
    _seed_wake(session, 2, 7, "dead")
    _seed_wake(session, 3, 8, "queued")
    session.flush()

    assert session.execute(_purge_agent_wakes_stmt(7)).rowcount == 2
    assert _agent_ids(session) == {8}


@pytest.mark.asyncio
async def test_reap_orphan_wakes_returns_purged_count():
    events = FakeWakeEvents()
    events.orphans = 148

    assert await ReapOrphanWakes(events).execute() == 148
    # 幂等：清完再跑就是 0
    assert await ReapOrphanWakes(events).execute() == 0


def test_backlog_judgement_excludes_orphans():
    # 100 条正常 + 50 条孤儿：正在跑的没有超阈值 → ok（孤儿不该拉响 warn）
    status, detail = evaluate_event_stream(
        backlog=EVENT_BACKLOG_WARN + 50, dead=3, orphan_wakes=50
    )
    assert status == "ok"
    assert "孤儿" in detail and "POST /wakes/reap" in detail


def test_backlog_judgement_still_warns_when_real_backlog_high():
    status, detail = evaluate_event_stream(
        backlog=EVENT_BACKLOG_WARN + 1 + 50, dead=0, orphan_wakes=50
    )
    assert status == "warn"
    assert f"积压 {EVENT_BACKLOG_WARN + 1} 条" in detail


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
            return 7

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
    assert result["data"]["orphans"] == 7
