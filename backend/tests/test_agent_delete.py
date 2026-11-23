"""删除 agent 的分流口径（`docs/architecture.md` §agent 生命周期）。

**没有历史 → 硬删**（行消失、名字可再用、私有 role/playbook 一起清）；
**有历史 → 软删**（`deleted_at` + `disabled`，行为记录原样留着）。
两条路都清运行时行、发 `agent.deleted`、不碰 `audit_log` / `event`。

用例分两层：

- 应用层（`DeleteAgent`）用桩 repo / purge / events 验证分流与幂等；
- SQL 层用 sqlite 跑 `shared.agent_purge` 里同一批 statement，验证「只删该删的」——
  预设 role/playbook（`agent_id IS NULL`）与审计/事件不动，部分唯一索引放行同名重建。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.identity.application.agents import DeleteAgent
from app.identity.application.users import ListMyAgentsPage, agent_payload
from app.identity.domain.models import AgentStatus
from app.shared.agent_purge.domain import (
    HISTORY_TABLES,
    OWNED_TABLES,
    RUNTIME_TABLES,
)
from app.shared.agent_purge.sql_store import (
    hard_delete_statement,
    inspect_statement,
    owned_delete_statements,
    runtime_delete_statements,
)
from app.shared.kernel.time import to_beijing_iso
from tests.test_agent_lifecycle import FakeIdentityRepo, FakePurge

NOW = datetime(2026, 11, 23, 9, 30, tzinfo=UTC)


class FakeEvents:
    def __init__(self) -> None:
        self.events: list = []

    async def append(self, event):
        self.events.append(event)
        return object(), True


class RecordingRepo(FakeIdentityRepo):
    """记录 `mark_agent_deleted` 是否被调过，用来区分两条路。"""

    def __init__(self) -> None:
        super().__init__()
        self.marked: list[int] = []

    async def mark_agent_deleted(self, agent_id: int, at: datetime):
        self.marked.append(agent_id)
        return await super().mark_agent_deleted(agent_id, at)


# -- 应用层：分流与幂等 -------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_history_hard_deletes_and_releases_name():
    repo = RecordingRepo()
    agent = repo.seed(agent_id=1)
    purge = FakePurge(has_history=False)
    events = FakeEvents()

    result = await DeleteAgent(repo, events, purge).execute(agent_id=1, now=NOW)

    assert result.mode == "hard"
    assert purge.hard_deleted == [1]
    assert purge.owned_purged == [1]
    assert purge.runtime_purged == [1]
    # 不写 deleted_at：行已经没了，软删水位没有意义
    assert repo.marked == []
    assert repo.agents[1].deleted_at is None
    (event,) = events.events
    assert event.type == "agent.deleted" and event.payload["mode"] == "hard"
    assert agent.status is AgentStatus.ACTIVE  # 入参对象不被就地改写


@pytest.mark.asyncio
async def test_history_soft_deletes_and_keeps_records():
    repo = RecordingRepo()
    repo.seed(agent_id=1)
    purge = FakePurge(counts={"note": 1})
    events = FakeEvents()

    result = await DeleteAgent(repo, events, purge).execute(agent_id=1, now=NOW)

    assert result.mode == "soft"
    assert repo.marked == [1]
    assert repo.agents[1].status is AgentStatus.DISABLED
    assert repo.agents[1].deleted_at == NOW
    # 历史行不清、私有配置也不清（角色/打法可能还被历史引用）
    assert purge.hard_deleted == []
    assert purge.owned_purged == []
    assert purge.runtime_purged == [1]
    (event,) = events.events
    assert event.payload["mode"] == "soft"


@pytest.mark.asyncio
async def test_second_delete_is_idempotent():
    repo = RecordingRepo()
    repo.seed(agent_id=1)
    purge = FakePurge(has_history=True)
    events = FakeEvents()

    await DeleteAgent(repo, events, purge).execute(agent_id=1, now=NOW)
    purged_once = list(purge.runtime_purged)
    marked_once = list(repo.marked)
    again = await DeleteAgent(repo, events, purge).execute(agent_id=1, now=NOW)

    assert again.mode == "soft"
    assert purge.runtime_purged == purged_once == [1]
    assert repo.marked == marked_once == [1]
    assert len(events.events) == 1


@pytest.mark.asyncio
async def test_admin_disabled_agent_without_deleted_at_can_be_deleted():
    """管理员手动停用（deleted_at NULL）不算删过：仍可硬删，名字仍可再用。"""
    repo = RecordingRepo()
    agent = repo.seed(agent_id=1)
    repo.agents[1] = replace(agent, status=AgentStatus.DISABLED)
    purge = FakePurge(has_history=False)

    result = await DeleteAgent(repo, FakeEvents(), purge).execute(agent_id=1, now=NOW)

    assert result.mode == "hard"
    assert purge.hard_deleted == [1]


# -- 列表：默认不列软删 ------------------------------------------------------------


class _ListRepo:
    def __init__(self, agents: list) -> None:
        self.agents = agents
        self.calls: list[bool] = []

    async def list_agents_by_owner_page(
        self, owner_user_id, *, offset, limit, include_deleted=False, status=None
    ):
        self.calls.append(include_deleted)
        return self.agents, len(self.agents)


@pytest.mark.asyncio
async def test_list_defaults_to_live_only_and_include_deleted_returns_all():
    repo = RecordingRepo()
    repo.seed(agent_id=1)
    repo.seed(agent_id=2)
    repo.agents[2] = await repo.mark_agent_deleted(2, NOW)
    live, deleted = repo.agents[1], repo.agents[2]
    listing = _ListRepo([live, deleted])

    await ListMyAgentsPage(listing).execute(1, page=1, page_size=10)
    result = await ListMyAgentsPage(listing).execute(
        1, page=1, page_size=10, include_deleted=True
    )

    assert listing.calls == [False, True]
    assert [item["agent_id"] for item in result.fact["items"]] == [1, 2]
    # 面向前端的时刻统一是北京时间（+08:00）带偏移的 ISO 串（docs/api-reference.md）
    assert result.fact["items"][1]["deleted_at"] == to_beijing_iso(NOW)
    assert result.fact["items"][1]["deleted_at"] == "2026-11-23T17:30:00+08:00"
    assert agent_payload(deleted)["deleted_at"] == to_beijing_iso(NOW)


# -- SQL 层：清单与语句 ------------------------------------------------------------


@pytest.fixture()
def sqlite_session(tmp_path):
    """按 `shared.agent_purge` 的清单手工建最小表：只区分 agent_id 归属。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'agent_purge.db'}")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE agent (id BIGINT PRIMARY KEY, name TEXT, deleted_at TIMESTAMP)"
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX uq_agent_name_active ON agent (name) "
                "WHERE deleted_at IS NULL"
            )
        )
        for name in (*HISTORY_TABLES, *RUNTIME_TABLES, *OWNED_TABLES):
            conn.execute(text(f"CREATE TABLE {name} (id INTEGER PRIMARY KEY, agent_id BIGINT)"))
        # 这两张表故意不在任何清单里：删除 agent 不能动审计与事件流
        conn.execute(text("CREATE TABLE audit_log (id INTEGER PRIMARY KEY, agent_id BIGINT)"))
        conn.execute(text("CREATE TABLE event (id INTEGER PRIMARY KEY, agent_id BIGINT)"))
    with Session(engine) as session:
        yield session


def test_soft_deleted_name_can_be_reused(sqlite_session: Session):
    sqlite_session.execute(
        text("INSERT INTO agent (id, name, deleted_at) VALUES (1, '阿武', :at)"), {"at": NOW}
    )
    # 同名、活着的行：部分唯一索引放行
    sqlite_session.execute(text("INSERT INTO agent (id, name) VALUES (2, '阿武')"))
    sqlite_session.commit()
    assert _scalar(sqlite_session, "SELECT count(*) FROM agent WHERE name='阿武'") == 2
    with pytest.raises(IntegrityError):
        sqlite_session.execute(text("INSERT INTO agent (id, name) VALUES (3, '阿武')"))
        sqlite_session.commit()
    sqlite_session.rollback()


def test_hard_deleted_name_can_be_reused(sqlite_session: Session):
    sqlite_session.execute(text("INSERT INTO agent (id, name) VALUES (1, '阿武')"))
    sqlite_session.execute(hard_delete_statement(1))
    sqlite_session.execute(text("INSERT INTO agent (id, name) VALUES (2, '阿武')"))
    sqlite_session.commit()
    assert _scalar(sqlite_session, "SELECT id FROM agent WHERE name='阿武'") == 2


def test_hard_delete_clears_private_config_only(sqlite_session: Session):
    # 1 = 该 agent 私有，2 = 预设（agent_id IS NULL）
    sqlite_session.execute(text("INSERT INTO role (id, agent_id) VALUES (1, 7), (2, NULL)"))
    sqlite_session.execute(text("INSERT INTO playbook (id, agent_id) VALUES (1, 7), (2, NULL)"))
    for statement in owned_delete_statements(7):
        sqlite_session.execute(statement)
    sqlite_session.commit()
    assert _scalars(sqlite_session, "SELECT id FROM role ORDER BY id") == [2]
    assert _scalars(sqlite_session, "SELECT id FROM playbook ORDER BY id") == [2]


def test_runtime_cleanup_never_touches_audit_or_event(sqlite_session: Session):
    sqlite_session.execute(text("INSERT INTO audit_log (id, agent_id) VALUES (1, 7)"))
    sqlite_session.execute(text("INSERT INTO event (id, agent_id) VALUES (1, 7)"))
    sqlite_session.execute(text("INSERT INTO apikey (id, agent_id) VALUES (1, 7)"))
    for statement in runtime_delete_statements(7):
        sqlite_session.execute(statement)
    sqlite_session.commit()
    assert _scalar(sqlite_session, "SELECT count(*) FROM apikey") == 0
    assert _scalar(sqlite_session, "SELECT count(*) FROM audit_log") == 1
    assert _scalar(sqlite_session, "SELECT count(*) FROM event") == 1
    assert "audit_log" not in {*HISTORY_TABLES, *OWNED_TABLES, *RUNTIME_TABLES}
    assert "event" not in {*HISTORY_TABLES, *OWNED_TABLES, *RUNTIME_TABLES}


def test_preview_counts_only_this_agent(sqlite_session: Session):
    sqlite_session.execute(text("INSERT INTO note (id, agent_id) VALUES (1, 7), (2, 7), (3, 8)"))
    sqlite_session.execute(text("INSERT INTO plan (id, agent_id) VALUES (1, 7)"))
    sqlite_session.commit()

    rows = sqlite_session.execute(inspect_statement(7)).all()
    counts = {row.table_name: row.rows for row in rows if row.rows}
    assert counts == {"note": 2, "plan": 1}
    assert len(rows) == len(HISTORY_TABLES)


def _scalar(session: Session, sql: str) -> int:
    return int(session.execute(text(sql)).scalar_one())


def _scalars(session: Session, sql: str) -> list[int]:
    return [int(value) for value in session.execute(text(sql)).scalars().all()]
