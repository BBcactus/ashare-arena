"""重投环（item 168）：一条唤醒被反复重投、反复判超时、反复写「已中断」。

线上现场（agent 4 / `wake:529`）：`human.directive` 于 02:39:41 入队，`run_record`
落下四条 run（331/335/339/342）全是 `timeout`，同一个 batch 里落了 4 条
`cancelled=true` 的 error——用户只点过一次中断，界面上却回放了 4 次「已中断」。
三个原因叠在一起，本文件逐条钉住：

1. `get_run_by_session` 取**最早**那条（已 timeout 的旧 run），于是 `wake.done`
   每次都「幂等」关不到正在跑的那条；那条 90 秒后被收尸回队，再重投。
2. `ClaimWakes` 一次认领 5 条、本机串行执行：排队中的 run 没有心跳被判 timeout。
3. `cancel` 事件对 batch 永久生效：重投进来的新一轮 1.4 秒就被杀，再写一条「已中断」。

前两条在 store/用例层用 sqlite 跑**真语句**（`SqlEventStore`），第三条在 listener 层
用假 client 跑 `_run_session` 的真实分支。
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.shared.events.application.wake import CompleteWake
from app.shared.events.domain.models import RunState
from app.shared.events.infrastructure.models import WakeQueue
from app.shared.events.infrastructure.sql_store import SqlEventStore
from tests.listener_uuid_fixtures import AGENT_4

SESSION_ID = "wake:529"
NOW = datetime(2026, 11, 24, 11, 5, tzinfo=UTC)


@pytest.fixture()
def sqlite_session(tmp_path):
    """`run_record` / `wake_queue` 的最小列；语句本身是 `SqlEventStore` 的原句。

    真实 DDL 带 PostgreSQL 的 `::jsonb` 默认值和部分索引，sqlite 建不出来——列名与
    类型按 `_run()` / `close_run` 实际读写的字段手写。
    """
    engine = create_engine(f"sqlite:///{tmp_path / 'wake_replay.db'}")
    WakeQueue.__table__.create(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE run_record ("
                "id BIGINT PRIMARY KEY, agent_id CHAR(32) NOT NULL, "
                "session_id VARCHAR(128) NOT NULL, state TEXT NOT NULL, "
                "trigger_event_id BIGINT, "
                "prompt_claim JSON, prompt_snapshot JSON, "
                "outcome TEXT, failure_reason TEXT, token_used BIGINT NOT NULL DEFAULT 0, "
                # 成本列（item 111 / S1）：`close_run` 会写、`_run()` 会读
                "token_measured BOOLEAN NOT NULL DEFAULT 0, "
                "token_input BIGINT NOT NULL DEFAULT 0, "
                "token_output BIGINT NOT NULL DEFAULT 0, "
                "token_cache_read BIGINT NOT NULL DEFAULT 0, "
                "token_cache_write BIGINT NOT NULL DEFAULT 0, "
                "token_billed BIGINT NOT NULL DEFAULT 0, "
                # 进度列（item 111 / S3）：心跳写、`_run()` 会读
                "token_live BIGINT NOT NULL DEFAULT 0, "
                "usage_source TEXT NOT NULL DEFAULT '', "
                # 上下文快照列（迁移 20261303_run_context_usage）：`_run()` 整行 select
                "context_used BIGINT, context_size BIGINT, context_source TEXT, "
                "context_updated_at TIMESTAMP, room_id BIGINT, "
                "origin TEXT NOT NULL DEFAULT '', access TEXT NOT NULL DEFAULT 'held', "
                # 静默补看运行账（迁移 20261298）：`_run()` 读整行时会 select 到
                "quiet_backlog JSON, "
                "started_at TIMESTAMP, last_heartbeat_at TIMESTAMP, ended_at TIMESTAMP)"
            )
        )
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


class _AsyncSessionAdapter:
    """把同步 sqlite `Session` 包成 `async` 接口，直接跑 `SqlEventStore` 的真语句。"""

    def __init__(self, session: Session) -> None:
        self._session = session

    async def execute(self, statement: Any):
        return self._session.execute(statement)

    async def commit(self) -> None:
        self._session.commit()


def _seed_run(
    session: Session, run_id: int, *, state: str, started: datetime, outcome: str | None = None
) -> None:
    session.execute(
        text(
            "INSERT INTO run_record "
            "(id, agent_id, session_id, state, outcome, started_at) "
            "VALUES (:id, :aid, :sid, :state, :outcome, :started)"
        ),
        {
            "id": run_id,
            "sid": SESSION_ID,
            "aid": AGENT_4.replace("-", ""),
            "state": state,
            "outcome": outcome,
            "started": started,
        },
    )


def _seed_wake(session: Session, *, status: str, attempts: int) -> None:
    session.execute(
        text(
            "INSERT INTO wake_queue (id, agent_id, event_id, status, attempts) "
            "VALUES (529, :aid, 10192, :status, :attempts)"
        ),
        {"status": status, "attempts": attempts, "aid": AGENT_4.replace("-", "")},
    )


def _wake_status(session: Session) -> str:
    return str(session.execute(text("SELECT status FROM wake_queue WHERE id=529")).scalar_one())


def _run_row(session: Session, run_id: int) -> tuple[str, str | None, str | None]:
    row = session.execute(
        text("SELECT state, outcome, ended_at FROM run_record WHERE id=:id"),
        {"id": run_id},
    ).one()
    return (row[0], row[1], row[2])


def _seed_529_history(session: Session) -> None:
    """复刻线上 `wake:529`：三条历史 run 依次 timeout，第四条正在跑。"""
    base = NOW - timedelta(minutes=40)
    _seed_run(session, 331, state=RunState.TIMEOUT.value, started=base)
    _seed_run(session, 335, state=RunState.TIMEOUT.value, started=base + timedelta(minutes=9))
    _seed_run(session, 339, state=RunState.TIMEOUT.value, started=base + timedelta(minutes=18))
    _seed_run(session, 342, state=RunState.RUNNING.value, started=base + timedelta(minutes=26))
    _seed_wake(session, status="running", attempts=4)


async def test_get_run_by_session_returns_the_running_one(sqlite_session: Session):
    """同一 session 多条 run 时，必须认「正在跑的那条」，不是最早那条。

    老实现 `.first()` 不带 order_by / state 过滤，返回 331（已 timeout），
    `CompleteWake` 于是永远走幂等分支，342 一直挂着被收成 timeout —— 这就是重投环的起点。
    """
    _seed_529_history(sqlite_session)
    store = SqlEventStore(_AsyncSessionAdapter(sqlite_session))  # type: ignore[arg-type]

    run = await store.get_run_by_session(SESSION_ID)

    assert run is not None
    assert run.id == 342
    assert run.state == RunState.RUNNING.value


async def test_get_run_by_session_falls_back_to_latest_when_nothing_runs(sqlite_session: Session):
    """一条 running 都没有时给**最新**一条：`wake.done` 的幂等分支拿到的是刚收尾的账。"""
    base = NOW - timedelta(minutes=40)
    _seed_run(sqlite_session, 331, state=RunState.TIMEOUT.value, started=base)
    _seed_run(
        sqlite_session,
        342,
        state=RunState.OK.value,
        started=base + timedelta(minutes=26),
        outcome="blocked",
    )
    store = SqlEventStore(_AsyncSessionAdapter(sqlite_session))  # type: ignore[arg-type]

    run = await store.get_run_by_session(SESSION_ID)

    assert run is not None and run.id == 342


async def test_complete_wake_closes_the_current_run_not_the_old_timeout(sqlite_session: Session):
    """`wake.done` 只关当前 run，历史 timeout 行原样保留（超时率统计靠它）。"""
    _seed_529_history(sqlite_session)
    store = SqlEventStore(_AsyncSessionAdapter(sqlite_session))  # type: ignore[arg-type]
    use_case = CompleteWake(store)

    fact = await use_case.execute(session_id=SESSION_ID, outcome="blocked", summary="重投跳过")

    assert fact["idempotent"] is False
    assert _run_row(sqlite_session, 342)[:2] == (RunState.OK.value, "blocked")
    assert _run_row(sqlite_session, 342)[2] is not None  # 有结束时间
    # 历史行一个字都不动
    assert _run_row(sqlite_session, 331)[:2] == (RunState.TIMEOUT.value, None)
    assert _run_row(sqlite_session, 335)[:2] == (RunState.TIMEOUT.value, None)
    # 唤醒收尾：状态 done，不再排下一轮
    assert _wake_status(sqlite_session) == "done"


async def test_complete_wake_is_idempotent_only_after_it_closed_its_own_run(sqlite_session: Session):
    """重复 done（重投/网络重试）走幂等分支，返回**上一轮的真实 outcome**，不是 None。"""
    _seed_529_history(sqlite_session)
    store = SqlEventStore(_AsyncSessionAdapter(sqlite_session))  # type: ignore[arg-type]
    use_case = CompleteWake(store)

    await use_case.execute(session_id=SESSION_ID, outcome="acted")
    again = await use_case.execute(session_id=SESSION_ID, outcome="acted")

    assert again["idempotent"] is True
    assert again["outcome"] == "acted"
    assert _wake_status(sqlite_session) == "done"


async def test_unknown_session_still_raises_not_found(sqlite_session: Session):
    """语义修正不能把「不存在的会话」变成幂等成功：BeforeFix 之外的行为要保住。"""
    from app.shared.kernel.errors import NotFound

    store = SqlEventStore(_AsyncSessionAdapter(sqlite_session))  # type: ignore[arg-type]

    with pytest.raises(NotFound):
        await CompleteWake(store).execute(session_id="wake:404", outcome="acted")


# -- listener 侧：重投幂等跳过 + 一次只认领一条 --------------------------------


class _FakeStateClient:
    """只实现 `_run_session` 早退路径要用的两个方法。"""

    def __init__(self, *, finished: bool) -> None:
        self.finished = finished
        self.state_calls: list[str] = []
        self.done_calls: list[tuple[str, str, str]] = []

    async def turn_state(self, batch_id: str) -> dict[str, bool]:
        self.state_calls.append(batch_id)
        return {"cancelled": False, "finished": self.finished}

    async def done(self, session_id: str, outcome: str, summary: str = "", **_: Any) -> None:
        self.done_calls.append((session_id, outcome, summary))


async def test_run_session_skips_redelivery_when_batch_already_finished(
    tmp_path, monkeypatch
) -> None:
    """batch 已有终态事件 = 这一轮已经收尾：不跑 CLI、不写 reset/error，ack done(blocked)。"""
    from app.agent.listener import daemon as daemon_mod

    def explode(*args: Any, **kwargs: Any):  # pragma: no cover - 被调用就算失败
        raise AssertionError("已有终态的 batch 不该再跑 CLI")

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", explode)
    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_4, cli="codex", workdir=tmp_path)
    )
    client = _FakeStateClient(finished=True)
    listener.client = client  # type: ignore[assignment]

    outcome = await listener._run_session(
        {
            "session_id": SESSION_ID,
            "run_id": 342,
            "agent_id": AGENT_4,
            "event_payload": {"batch_id": "turn-e03596dc"},
        }
    )

    assert outcome is None
    assert client.state_calls == ["turn-e03596dc"]
    assert client.done_calls == [(SESSION_ID, "blocked", "本轮已有终态，重投跳过")]
    # 没有建 runs 目录、没有写任何 turn 事件（FakeStateClient 压根没实现）
    assert not (tmp_path / "agent-d51d9b8e-4a3b-4733-9f2c-000000000004" / "runs").exists()


async def test_drain_claims_one_at_a_time(tmp_path) -> None:
    """串行执行就必须一次只认领一条，否则排队中的 run 90 秒无心跳被判 timeout。"""
    from app.agent.listener import daemon as daemon_mod

    class _Client:
        def __init__(self) -> None:
            self.limits: list[int] = []
            self.queue = [
                {"session_id": "wake:1", "run_id": 1},
                {"session_id": "wake:2", "run_id": 2},
                {"session_id": "wake:3", "run_id": 3},
            ]

        async def claim(self, *, agent_id=None, limit=5):
            self.limits.append(limit)
            return self.queue[:limit] if self.queue else []

    client = _Client()
    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_4, cli="codex", workdir=tmp_path)
    )
    listener.client = client  # type: ignore[assignment]

    async def fake_session(item):
        # 默认上限 1：同一时刻容器里只有当前这一轮，且自更新闸保持忙
        assert list(listener._active_runs) == [item["run_id"]]
        assert listener._busy is True
        await asyncio.sleep(0)  # 让出事件循环：若有并发，这里就会露出第二轮
        client.queue.remove(item)

    listener._run_session = fake_session  # type: ignore[method-assign]

    assert listener.config.max_concurrent_runs == 1
    assert await listener._drain() == 3
    assert client.limits == [1, 1, 1, 1]  # 三条 + 最后探空
    assert client.queue == []
    assert listener._active_runs == {}
    assert listener._busy is False
