"""删除 agent 的分流口径（`docs/architecture.md` §agent 生命周期）。

**没有历史 → 硬删**（行消失、名字可再用、私有 role/playbook 一起清）；
**有历史 → 软删**（`deleted_at` + `disabled`，行为记录原样留着）。
两条路都清运行时行、发 `agent.deleted`、不碰 `audit_log` / `event`；
**有持仓或在途委托 → 409 拒绝**，什么都不写（item 151）。

用例分两层：

- 应用层（`DeleteAgent`）用桩 repo / purge 验证分流、幂等与拦截；
- SQL 层用 sqlite 跑 `shared.agent_purge` 里同一批 statement，验证「只删该删的」——
  预设 role/playbook（`agent_id IS NULL`）与审计/事件不动，部分唯一索引放行同名重建。

SQL 层的假表**列名必须与真实库一致**：`apikey` 只有 `principal_id`、没有 `agent_id`。
item 151 的 500 正是因为假表随手给了 `apikey.agent_id`，把真实的缺列藏了整整一个版本。
真实 schema 的守卫在 `tests/test_agent_delete_db.py`（information_schema 对照）。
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
from app.identity.domain.models import AgentStatus, ApiKeyStatus
from app.shared.agent_purge.domain import (
    HISTORY_TABLES,
    OWNED_TABLES,
    PRINCIPAL_KEYED_TABLES,
    RUNTIME_TABLES,
    history_owner_columns,
)
from app.shared.agent_purge.sql_store import (
    exposure_statement,
    hard_delete_statement,
    inspect_statement,
    owned_delete_statements,
    runtime_delete_statements,
)
from app.shared.kernel.errors import Conflict
from app.shared.kernel.time import to_beijing_iso
from tests.test_agent_lifecycle import FakeIdentityRepo, FakePurge

NOW = datetime(2026, 11, 23, 9, 30, tzinfo=UTC)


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

    result = await DeleteAgent(repo, purge).execute(agent_id=1, now=NOW)

    assert result.mode == "hard"
    assert purge.hard_deleted == [1]
    assert purge.owned_purged == [1]
    # 清运行时行时把 agent 的 principal_id 一起带下去：`apikey` 挂在 principal 上
    assert purge.runtime_purged == [(1, 101)]
    # 不写 deleted_at：行已经没了，软删水位没有意义
    assert repo.marked == []
    assert repo.agents[1].deleted_at is None
    (event,) = repo.emitted
    assert event.type == "agent.deleted" and event.payload["mode"] == "hard"
    assert agent.status is AgentStatus.ACTIVE  # 入参对象不被就地改写


@pytest.mark.asyncio
async def test_history_soft_deletes_and_keeps_records():
    repo = RecordingRepo()
    repo.seed(agent_id=1)
    purge = FakePurge(counts={"note": 1})

    result = await DeleteAgent(repo, purge).execute(agent_id=1, now=NOW)

    assert result.mode == "soft"
    assert repo.marked == [1]
    assert repo.agents[1].status is AgentStatus.DISABLED
    assert repo.agents[1].deleted_at == NOW
    # 历史行不清、私有配置也不清（角色/打法可能还被历史引用）
    assert purge.hard_deleted == []
    assert purge.owned_purged == []
    assert purge.runtime_purged == [(1, 101)]
    (event,) = repo.emitted
    assert event.payload["mode"] == "soft"


@pytest.mark.asyncio
async def test_second_delete_is_idempotent():
    repo = RecordingRepo()
    repo.seed(agent_id=1)
    purge = FakePurge(has_history=True)

    await DeleteAgent(repo, purge).execute(agent_id=1, now=NOW)
    purged_once = list(purge.runtime_purged)
    marked_once = list(repo.marked)
    again = await DeleteAgent(repo, purge).execute(agent_id=1, now=NOW)

    assert again.mode == "soft"
    assert purge.runtime_purged == purged_once == [(1, 101)]
    assert repo.marked == marked_once == [1]
    assert len(repo.emitted) == 1


@pytest.mark.asyncio
async def test_admin_disabled_agent_without_deleted_at_can_be_deleted():
    """管理员手动停用（deleted_at NULL）不算删过：仍可硬删，名字仍可再用。"""
    repo = RecordingRepo()
    agent = repo.seed(agent_id=1)
    repo.agents[1] = replace(agent, status=AgentStatus.DISABLED)
    purge = FakePurge(has_history=False)

    result = await DeleteAgent(repo, purge).execute(agent_id=1, now=NOW)

    assert result.mode == "hard"
    assert purge.hard_deleted == [1]


# -- 在途资产拒绝删除（item 151） ---------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("positions", "open_orders"),
    [(1, 0), (0, 2), (3, 1)],
    ids=["holding_only", "open_orders_only", "both"],
)
async def test_delete_blocked_while_holding_positions_or_open_orders(positions, open_orders):
    """有持仓或在途委托 → 409 `agent.delete_blocked`，且**什么都不写**。"""
    repo = RecordingRepo()
    repo.seed(agent_id=1)
    key = repo.seed_key(repo.agents[1])
    purge = FakePurge(has_history=False, positions=positions, open_orders=open_orders, accounts=1)

    with pytest.raises(Conflict) as excinfo:
        await DeleteAgent(repo, purge).execute(agent_id=1, now=NOW)

    assert excinfo.value.code == "agent.delete_blocked"
    assert excinfo.value.http_status == 409
    assert excinfo.value.detail["position_count"] == positions
    assert excinfo.value.detail["open_order_count"] == open_orders
    # 拦截发生在任何写之前：key 没吊销、引擎没解绑、运行时行没清、事件没发、没标软删
    assert repo.keys[key.id].status is ApiKeyStatus.ACTIVE
    assert repo.agents[1].deleted_at is None
    assert repo.agents[1].status is AgentStatus.ACTIVE
    assert repo.marked == []
    assert purge.runtime_purged == [] and purge.hard_deleted == [] and purge.owned_purged == []
    assert repo.emitted == []
    assert repo.commits == 0


@pytest.mark.asyncio
async def test_delete_allowed_after_positions_are_flat():
    """平仓撤单后同一个 agent 就能删了：拦截只看当下在途，不是永久标记。"""
    repo = RecordingRepo()
    repo.seed(agent_id=1)
    blocked = FakePurge(has_history=False, positions=1, accounts=1)

    with pytest.raises(Conflict):
        await DeleteAgent(repo, blocked).execute(agent_id=1, now=NOW)

    flat = FakePurge(has_history=False, positions=0, open_orders=0, accounts=1)
    result = await DeleteAgent(repo, flat).execute(agent_id=1, now=NOW)

    assert result.mode == "hard"
    assert flat.hard_deleted == [1]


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


# sqlite 假表的附加列：与真实库对齐到「清理语句会用到的那几列」为止。
# 归属列不在这里：`apikey` 只有 `principal_id`（见 PRINCIPAL_KEYED_TABLES）。
_EXTRA_COLUMNS: dict[str, tuple[str, ...]] = {
    "agent_account_binding": ("account_id BIGINT", "revoked_at TIMESTAMP"),
    "pairing_code": ("principal_id BIGINT",),
    "principal_session": ("principal_id BIGINT",),
    # 在途委托按 agent 归属 + 状态判定（`oms_order` 本身在 HISTORY 清单里，已有 agent_id）
    "oms_order": ("status TEXT",),
}


@pytest.fixture()
def sqlite_session(tmp_path):
    """按 `shared.agent_purge` 的清单建表，**归属列与真实库逐表一致**。

    `apikey` 建成 `principal_id` 就够——真实库根本没有 `apikey.agent_id`
    （item 151 的 500 就是因为假表多给了这一列）。
    """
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
            if name in PRINCIPAL_KEYED_TABLES:
                owner_columns: tuple[str, ...] = ("principal_id",)
            elif name in HISTORY_TABLES:
                owner_columns = history_owner_columns(name)
            else:
                owner_columns = ("agent_id",)
            columns = [
                *(f"{column} BIGINT" for column in owner_columns),
                *_EXTRA_COLUMNS.get(name, ()),
            ]
            conn.execute(
                text(f"CREATE TABLE {name} (id INTEGER PRIMARY KEY, {', '.join(columns)})")
            )
        # 这两张表故意不在任何清单里：删除 agent 不能动审计与事件流
        conn.execute(text("CREATE TABLE audit_log (id INTEGER PRIMARY KEY, agent_id BIGINT)"))
        conn.execute(text("CREATE TABLE event (id INTEGER PRIMARY KEY, agent_id BIGINT)"))
        # 在途判定要读的交易域表（只读）
        conn.execute(
            text(
                "CREATE TABLE capital_account (id INTEGER PRIMARY KEY, owner_agent_id BIGINT, "
                "principal_id BIGINT)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE oms_position (id INTEGER PRIMARY KEY, account_id BIGINT, "
                "qty_total INTEGER)"
            )
        )
        # 非 `*_agent_id*` 列的 agent 引用（P2-4）：`target_kind='agent' AND target_id=str(id)`
        conn.execute(
            text(
                "CREATE TABLE channel_binding (id INTEGER PRIMARY KEY, "
                "target_kind TEXT, target_id TEXT)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE channel_link_code (id INTEGER PRIMARY KEY, "
                "target_kind TEXT, target_id TEXT)"
            )
        )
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
    sqlite_session.execute(text("INSERT INTO apikey (id, principal_id) VALUES (1, 101)"))
    for statement in runtime_delete_statements(7, 101):
        sqlite_session.execute(statement)
    sqlite_session.commit()
    assert _scalar(sqlite_session, "SELECT count(*) FROM apikey") == 0
    assert _scalar(sqlite_session, "SELECT count(*) FROM audit_log") == 1
    assert _scalar(sqlite_session, "SELECT count(*) FROM event") == 1
    assert "audit_log" not in {*HISTORY_TABLES, *OWNED_TABLES, *RUNTIME_TABLES}
    assert "event" not in {*HISTORY_TABLES, *OWNED_TABLES, *RUNTIME_TABLES}


def test_runtime_cleanup_clears_agent_targeted_channel_rows_only(sqlite_session: Session):
    """P2-4：`channel_binding` / `channel_link_code` 的 agent 引用在 target_id 文本列，
    只删 `target_kind='agent' AND target_id=str(agent)`，别的目标/别的 agent 不动。"""
    sqlite_session.execute(
        text(
            "INSERT INTO channel_binding (id, target_kind, target_id) VALUES "
            "(1, 'agent', '7'), (2, 'agent', '8'), (3, 'room', '7'), (4, 'user', '7')"
        )
    )
    sqlite_session.execute(
        text(
            "INSERT INTO channel_link_code (id, target_kind, target_id) VALUES "
            "(1, 'agent', '7'), (2, 'agent', '8'), (3, 'room', '7')"
        )
    )
    for statement in runtime_delete_statements(7, 101):
        sqlite_session.execute(statement)
    sqlite_session.commit()

    assert _scalars(sqlite_session, "SELECT id FROM channel_binding ORDER BY id") == [2, 3, 4]
    assert _scalars(sqlite_session, "SELECT id FROM channel_link_code ORDER BY id") == [2, 3]


def test_runtime_cleanup_deletes_apikey_by_principal_only(sqlite_session: Session):
    """`apikey` 挂在 principal 上：只删这个 agent 的 principal，别人的 key 一根不动。"""
    sqlite_session.execute(
        text("INSERT INTO apikey (id, principal_id) VALUES (1, 101), (2, 101), (3, 202)")
    )
    sqlite_session.execute(
        text("INSERT INTO pairing_code (id, agent_id, principal_id) VALUES (1, 7, 101)")
    )
    for statement in runtime_delete_statements(7, 101):
        sqlite_session.execute(statement)
    sqlite_session.commit()

    assert _scalars(sqlite_session, "SELECT id FROM apikey ORDER BY id") == [3]
    assert _scalar(sqlite_session, "SELECT count(*) FROM pairing_code") == 0


def test_exposure_counts_owned_and_bound_accounts(sqlite_session: Session):
    """在途盘点：自己名下的账户 + 绑定账户；只算非零持仓与未完成委托。"""
    # 10 = agent 7 名下的比赛账户，11 = 绑定给 agent 7，12 = 别人的
    sqlite_session.execute(
        text(
            "INSERT INTO capital_account (id, owner_agent_id, principal_id) "
            "VALUES (10, 7, 999), (12, 8, 999), (13, NULL, 101)"
        )
    )
    sqlite_session.execute(
        text(
            "INSERT INTO agent_account_binding (id, agent_id, account_id, revoked_at) "
            "VALUES (1, 7, 11, NULL), (2, 7, 12, NULL), (3, 8, 12, NULL)"
        )
    )
    sqlite_session.execute(
        text(
            "INSERT INTO oms_position (id, account_id, qty_total) "
            "VALUES (1, 10, 300), (2, 10, 0), (3, 12, 500)"
        )
    )
    sqlite_session.execute(
        text(
            "INSERT INTO oms_order (id, agent_id, status) VALUES "
            "(1, NULL, 'submitted'),"
            "(2, 7, 'filled'),"
            "(3, 7, 'partial'),"
            "(4, 8, 'submitted')"
        )
    )
    sqlite_session.commit()

    # 13 = 挂在 agent 7 自己的 principal(101) 下、没有绑定行，一样能下单，必须算进来
    row = sqlite_session.execute(exposure_statement(7, 101)).one()
    # 账户 10（自己名下）、11/12（绑定行）、13（principal 名下）
    assert int(row.accounts) == 4
    # 持仓按账户算：10 的两条里只有 qty_total=300 那条算，12 是绑定来的账户也算
    assert int(row.positions) == 2
    # 在途委托按 agent 算：只有 99 上的 partial 是这个 agent 下的；10 上的 filled 不算，
    # 11 / 12 上的 submitted 属于别人，不能因为它拦着这个 agent 不让删
    assert int(row.orders) == 1

    empty = sqlite_session.execute(exposure_statement(12345, 999999)).one()
    assert (int(empty.accounts), int(empty.positions), int(empty.orders)) == (0, 0, 0)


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
