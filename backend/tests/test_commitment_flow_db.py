"""承诺履约真库链路：用户原话 → 持久化议程 → 派发 → run/工具/产物 → 可查证据。

纯判定在 `tests/test_commitment_evidence.py`；这里只测假表测不出来的东西：

1. 创建承诺与「下一次」议程真的在同一事务落库，派发回写 `trigger_event_id`；
2. 每交易日承诺在派发后补下一次，重启 / 重复派发不会重复落行；
3. 强制换会话（新连接、无语义检索）后仍靠 `run_record.trigger_event_id`、
   `agent_output.run_id` 与工具事件 `source_event_id` 找回证据；
4. 取消 / 改期收敛未来 pending 行，跨作用域读不到；
5. 普通议程不因承诺履约规则改变原有 `agenda_done` 行为。

本文件要求项目正常 conftest；测试库必须是隔离 PG：
`ARENA_TEST_DATABASE_URL=postgresql+asyncpg://postgres@127.0.0.1:55439/commitment_it`。
不碰共享开发库、真实 listener、行情或账户。
"""
from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.agent.application.commitments import (
    CancelCommitment,
    CreateCommitment,
    GrantReadOnlyTool,
    ListCommitments,
    RescheduleCommitment,
    RevokeReadOnlyTool,
)
from app.agent.application.wake import AgendaDispatcher
from app.agent.domain.commitment import (
    REASON_AGENDA_DONE_NOT_SUFFICIENT,
    Cadence,
    FulfillmentStatus,
)
from app.agent.infrastructure.commitment_repository import (
    SqlCommitmentEvidenceRepository,
)
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict, NotFound
from app.shared.kernel.time import CN_TZ

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

OWNER_ID = uuid.UUID("11111111-2222-4333-8444-555555555555")
# 2026-12-15 周二、2026-12-16 周三，都是交易日；12-19/20 周末。
DAY1 = datetime(2026, 12, 15, 9, 0, tzinfo=CN_TZ)
DAY1_TRIGGER = datetime(2026, 12, 15, 9, 30, tzinfo=CN_TZ)
DAY2_TRIGGER = datetime(2026, 12, 16, 9, 30, tzinfo=CN_TZ)


class Env:
    def __init__(self, agent_id: uuid.UUID, principal_id: uuid.UUID) -> None:
        self.agent_id = agent_id
        self.principal_id = principal_id


async def _spawn() -> Env:
    tag = f"cm-flow-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        principal_id = (
            await session.execute(
                text(
                    "insert into principal (kind, display_name) values ('agent', :tag) returning id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "insert into agent (principal_id, name, role, memory_namespace, owner_user_id) "
                    "values (:pid, :name, '稳健打板手', :ns, :owner) returning id"
                ),
                {
                    "pid": principal_id,
                    "name": tag,
                    "ns": f"agent.{tag}",
                    "owner": OWNER_ID,
                },
            )
        ).scalar_one()
        await session.commit()
    return Env(agent_id=agent_id, principal_id=principal_id)


async def _cleanup(env: Env) -> None:
    async with session_scope() as session:
        await session.execute(
            text("delete from agent_readonly_tool where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from agent_commitment where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from agenda_item where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from agent_output where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from run_record where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text(
                "delete from agent_conversation_events where conversation_id in "
                "(select id from agent_conversation where agent_id = :agent)"
            ),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from agent_conversation where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from wake_queue where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from chat_message where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from bridge_channel where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from agent where id = :agent"), {"agent": env.agent_id}
        )
        await session.execute(
            text("delete from principal where id = :pid"), {"pid": env.principal_id}
        )
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def env() -> AsyncIterator[Env]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1 from agent_commitment limit 1"))
    except Exception as exc:  # noqa: BLE001 - 没库/没迁移只表示本机跑不了真库用例
        pytest.skip(f"承诺履约真库用例需要隔离 Postgres + alembic head：{exc}")
    spawned = await _spawn()
    try:
        yield spawned
    finally:
        await _cleanup(spawned)


async def _chat(env: Env, *, role: str, content: str) -> int:
    async with session_scope() as session:
        message_id = (
            await session.execute(
                text(
                    "insert into chat_message (agent_id, role, content) "
                    "values (:agent, :role, :content) returning id"
                ),
                {"agent": env.agent_id, "role": role, "content": content},
            )
        ).scalar_one()
        await session.commit()
    return int(message_id)


async def _create(
    env: Env,
    *,
    now: datetime,
    due_at: datetime,
    cadence: Cadence = Cadence.ONCE,
    tools: list[str] | None = None,
    artifacts: list[str] | None = None,
    source_message_id: int | None = None,
    reply_message_id: int | None = None,
    title: str = "盘前必看市场情绪，并写一条盘前笔记",
) -> dict:
    async with session_scope() as session:
        return await CreateCommitment(SqlAgentRepository(session)).execute(
            agent_id=env.agent_id,
            owner_user_id=OWNER_ID,
            room_id=None,
            title=title,
            due_at=due_at,
            cadence=cadence,
            execution_window=timedelta(hours=1),
            required_tools=tools if tools is not None else ["emotion_get"],
            required_artifacts=artifacts if artifacts is not None else ["note"],
            source_message_id=source_message_id,
            reply_message_id=reply_message_id,
            now=now,
        )


async def _grant(env: Env, name: str) -> None:
    async with session_scope() as session:
        await GrantReadOnlyTool(SqlAgentRepository(session)).execute(
            agent_id=env.agent_id, owner_user_id=OWNER_ID, name=name
        )


async def _revoke(env: Env, name: str) -> dict:
    async with session_scope() as session:
        fact = await RevokeReadOnlyTool(
            SqlAgentRepository(session), SqlCommitmentEvidenceRepository(session)
        ).execute(agent_id=env.agent_id, name=name)
        await session.commit()
    return fact


async def _reschedule(
    env: Env,
    *,
    commitment_id: str,
    now: datetime,
    due_at: datetime,
    title: str = "盘前必看市场情绪，并写一条盘前笔记",
    cadence: Cadence = Cadence.ONCE,
    tools: list[str] | None = None,
    artifacts: list[str] | None = None,
    reply_message_id: int | None = None,
) -> dict:
    async with session_scope() as session:
        repo = SqlAgentRepository(session)
        fact = await RescheduleCommitment(
            repo, SqlCommitmentEvidenceRepository(session), CreateCommitment(repo)
        ).execute(
            commitment_id=commitment_id,
            agent_id=env.agent_id,
            owner_user_id=OWNER_ID,
            room_id=None,
            title=title,
            due_at=due_at,
            cadence=cadence,
            execution_window=timedelta(hours=1),
            required_tools=tools if tools is not None else ["emotion_get"],
            required_artifacts=artifacts if artifacts is not None else ["note"],
            reply_message_id=reply_message_id,
            now=now,
        )
        await session.commit()
    return fact


async def _dispatch(env: Env, *, now: datetime) -> int:
    async with session_scope() as session:
        dispatched = await AgendaDispatcher(
            SqlAgentRepository(session), SqlEventStore(session)
        ).execute(now=now)
        await session.commit()
    return dispatched


async def _agenda_rows(agent_id: uuid.UUID) -> list[dict]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "select id, due_at, status, commitment_id, trigger_event_id, "
                    "dispatched_at from agenda_item where agent_id = :agent "
                    "order by due_at, id"
                ),
                {"agent": agent_id},
            )
        ).mappings()
        return [dict(row) for row in rows]


async def _event_payload(event_id: int) -> dict:
    async with session_scope() as session:
        payload = (
            await session.execute(
                text("select payload from event where id = :id"), {"id": event_id}
            )
        ).scalar_one()
    return dict(payload)


async def _online(env: Env, at: datetime) -> None:
    async with session_scope() as session:
        await session.execute(
            text("delete from bridge_channel where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text(
                "insert into bridge_channel (agent_id, kind, status, last_seen_at) "
                "values (:agent, 'sse', 'connected', :at)"
            ),
            {"agent": env.agent_id, "at": at},
        )
        await session.commit()


async def _run(
    env: Env,
    *,
    trigger_event_id: int,
    started_at: datetime,
    ended_at: datetime,
    state: str = "ok",
    outcome: str = "acted",
) -> int:
    async with session_scope() as session:
        run_id = (
            await session.execute(
                text(
                    "insert into run_record "
                    "(agent_id, session_id, trigger_event_id, state, outcome, room_id, "
                    "origin, access, started_at, ended_at, last_heartbeat_at) "
                    "values (:agent, :session, :trigger, :state, :outcome, null, "
                    "'scheduler', 'held', :started, :ended, :ended) returning id"
                ),
                {
                    "agent": env.agent_id,
                    "session": f"wake:{trigger_event_id}",
                    "trigger": trigger_event_id,
                    "state": state,
                    "outcome": outcome,
                    "started": started_at,
                    "ended": ended_at,
                },
            )
        ).scalar_one()
        await session.commit()
    return int(run_id)


async def _tool_pair(
    env: Env,
    *,
    run_id: int,
    call_id: str,
    name: str,
    at: datetime,
    as_of: datetime | None,
    status: str = "ok",
    content: str | None = None,
    provider: str = "mcp",
    tool_input: dict | None = None,
) -> None:
    payload = {
        "fact": {"emotion": 51.2},
        "gap": [],
        "evidence": "synthetic",
        "as_of": as_of.isoformat() if as_of is not None else None,
    }
    async with session_scope() as session:
        conversation_id = (
            await session.execute(
                text(
                    "insert into agent_conversation (agent_id) values (:agent) "
                    "on conflict (agent_id) do update set updated_at = now() returning id"
                ),
                {"agent": env.agent_id},
            )
        ).scalar_one()
        base = (
            await session.execute(
                text(
                    "select coalesce(max(sequence), 0) from agent_conversation_events "
                    "where conversation_id = :conversation"
                ),
                {"conversation": conversation_id},
            )
        ).scalar_one()
        await session.execute(
            text(
                "insert into agent_conversation_events "
                "(conversation_id, batch_id, sequence, kind, payload, source_event_id, created_at) values "
                "(:conversation, :batch, :seq, 'tool_call', :payload, :source, :at)"
            ),
            {
                "conversation": conversation_id,
                "batch": f"turn-run-{run_id}",
                "seq": base + 1,
                "payload": json.dumps(
                    {
                        "call_id": call_id,
                        "name": name,
                        "title": name,
                        "provider": provider,
                        "status": "running",
                        "input": tool_input or {},
                    }
                ),
                "source": f"{run_id}:tool_call:{call_id}",
                "at": at,
            },
        )
        await session.execute(
            text(
                "insert into agent_conversation_events "
                "(conversation_id, batch_id, sequence, kind, payload, source_event_id, created_at) values "
                "(:conversation, :batch, :seq, 'tool_result', :payload, :source, :at)"
            ),
            {
                "conversation": conversation_id,
                "batch": f"turn-run-{run_id}",
                "seq": base + 2,
                "payload": json.dumps(
                    {
                        # 真实 listener 的 `_result_event` 不带 name：工具名只能由
                        # 同一 call_id 的 tool_call 归一得到。
                        "call_id": call_id,
                        "status": status,
                        "content": content if content is not None else payload,
                        "truncated": False,
                        "bytes": 64,
                    }
                ),
                "source": f"{run_id}:tool_result:{call_id}",
                "at": at + timedelta(seconds=30),
            },
        )
        await session.commit()


async def _output(
    env: Env,
    *,
    run_id: int | None,
    slug: str,
    created_at: datetime,
    kind: str = "note",
) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "insert into agent_output "
                "(agent_id, run_id, kind, title, slug, content_md, content_sha256, "
                "visibility, room_id, as_of, version, size_bytes, created_at, updated_at) "
                "values (:agent, :run, :kind, :title, :slug, '盘前情绪 51.2', :sha, "
                "'private', null, :at, 1, 12, :at, :at)"
            ),
            {
                "agent": env.agent_id,
                "run": run_id,
                "kind": kind,
                "title": "盘前笔记",
                "slug": slug,
                "sha": "0" * 64,
                "at": created_at,
            },
        )
        await session.commit()


async def _subscribe(env: Env, *, on: list[str], budget: dict | None = None) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                'insert into wake_policy (agent_id, "on", "where", priority, budget) '
                "values (:agent, cast(:on as jsonb), '{}'::jsonb, 2, cast(:budget as jsonb)) "
                'on conflict (agent_id) do update set "on" = excluded."on", '
                "budget = excluded.budget"
            ),
            {
                "agent": env.agent_id,
                "on": json.dumps(on),
                "budget": json.dumps(budget or {}),
            },
        )
        await session.commit()


async def _wake_count(env: Env) -> int:
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    text("select count(*) from wake_queue where agent_id = :agent"),
                    {"agent": env.agent_id},
                )
            ).scalar_one()
        )


async def _wake_statuses(env: Env) -> list[str]:
    async with session_scope() as session:
        return list(
            (
                await session.execute(
                    text("select status from wake_queue where agent_id = :agent order by id"),
                    {"agent": env.agent_id},
                )
            ).scalars()
        )


async def _list(env: Env, *, now: datetime, owner: uuid.UUID | None = OWNER_ID) -> dict:
    async with session_scope() as session:
        return await ListCommitments(
            SqlAgentRepository(session), SqlCommitmentEvidenceRepository(session)
        ).execute(agent_id=env.agent_id, owner_user_id=owner, now=now)


def _item(fact: dict, *, commitment_id: str) -> dict:
    for item in fact["items"]:
        if item["commitment"]["commitment_id"] == commitment_id:
            return item
    raise AssertionError(f"没有承诺 {commitment_id}：{fact['items']!r}")


def _occurrence(fact: dict, *, at: datetime) -> dict:
    for item in fact["items"]:
        for occurrence in item["occurrences"]:
            if datetime.fromisoformat(occurrence["occurrence_at"]) == at:
                return occurrence
    raise AssertionError(f"没有 {at} 这次 occurrence：{fact['items']!r}")


async def test_duplicate_create_request_keeps_one_commitment_and_one_agenda(
    env: Env,
) -> None:
    """MCP / REST 超时重试同一请求，不能多出第二份承诺或第二条同刻议程。"""
    source_id = await _chat(env, role="user", content="明天盘前看情绪，别重复排。")
    first = await _create(
        env,
        now=DAY1,
        due_at=DAY1_TRIGGER,
        source_message_id=source_id,
    )
    second = await _create(
        env,
        now=DAY1 + timedelta(seconds=5),
        due_at=DAY1_TRIGGER,
        source_message_id=source_id,
    )

    assert first["commitment"]["commitment_id"] == second["commitment"]["commitment_id"]
    assert second["idempotent_replay"] is True
    assert second["agenda_id"] == first["agenda_id"]
    rows = await _agenda_rows(env.agent_id)
    assert len([row for row in rows if row["commitment_id"]]) == 1

    async with session_scope() as session:
        count = (
            await session.execute(
                text("select count(*) from agent_commitment where agent_id = :agent"),
                {"agent": env.agent_id},
            )
        ).scalar_one()
    assert count == 1


async def test_canceled_commitment_retry_does_not_resurrect_agenda(env: Env) -> None:
    source_id = await _chat(env, role="user", content="取消后重试不能自己复活。")
    created = await _create(
        env,
        now=DAY1,
        due_at=DAY1_TRIGGER,
        source_message_id=source_id,
    )
    commitment_id = created["commitment"]["commitment_id"]
    async with session_scope() as session:
        await CancelCommitment(
            SqlAgentRepository(session), SqlCommitmentEvidenceRepository(session)
        ).execute(
            commitment_id=commitment_id,
            agent_id=env.agent_id,
            owner_user_id=OWNER_ID,
            now=DAY1 + timedelta(minutes=1),
        )
        await session.commit()

    replay = await _create(
        env,
        now=DAY1 + timedelta(minutes=2),
        due_at=DAY1_TRIGGER,
        source_message_id=source_id,
    )

    assert replay["commitment"]["commitment_id"] == commitment_id
    assert replay["idempotent_replay"] is True
    assert replay["scheduled"] is False
    rows = await _agenda_rows(env.agent_id)
    assert [row for row in rows if row["status"] == "pending"] == []


async def test_daily_commitment_survives_new_session_and_fulfills_from_durable_evidence(
    env: Env,
) -> None:
    source_id = await _chat(
        env,
        role="user",
        content="每个交易日盘前先看市场情绪，再写一条盘前笔记；别只说我记下了。",
    )
    await _online(env, at=DAY1 - timedelta(seconds=10))
    created = await _create(
        env,
        now=DAY1,
        due_at=DAY1_TRIGGER,
        cadence=Cadence.EVERY_TRADING_DAY,
        source_message_id=source_id,
    )
    # ① 只有持久化回执行 + 未来触发才算已安排；这里同时断言库里真有 agenda 行。
    assert created["scheduled"] is True
    assert created["next_trigger_at"] == DAY1_TRIGGER.isoformat()
    first = (await _agenda_rows(env.agent_id))[0]
    assert first["status"] == "pending"
    assert first["commitment_id"] == created["commitment"]["commitment_id"]

    # 12-19 周末不虚排：下一次是 12-16，不是 +1 自然日。
    assert await _dispatch(env, now=DAY1_TRIGGER) == 1
    rows = await _agenda_rows(env.agent_id)
    assert len(rows) == 2
    assert rows[0]["status"] == "due"
    assert rows[0]["trigger_event_id"] is not None
    assert rows[0]["dispatched_at"] is not None
    assert rows[1]["due_at"] == DAY2_TRIGGER
    assert rows[1]["status"] == "pending"
    payload = await _event_payload(int(rows[0]["trigger_event_id"]))
    assert payload["commitment_id"] == created["commitment"]["commitment_id"]
    assert payload["occurrence_at"] == DAY1_TRIGGER.isoformat()
    assert payload["deadline"] == (DAY1_TRIGGER + timedelta(hours=1)).isoformat()
    assert payload["required_tools"] == ["emotion_get"]
    assert payload["required_artifacts"] == ["note"]

    # 重投 / 重启：同一批 due 再跑一遍，不会重复落行或重复投事件。
    assert await _dispatch(env, now=DAY1_TRIGGER) == 0
    assert len(await _agenda_rows(env.agent_id)) == 2

    # 强制换会话 = 新建 run，只有 trigger_event_id 能把它钉到这次承诺。
    run_id = await _run(
        env,
        trigger_event_id=int(rows[0]["trigger_event_id"]),
        started_at=DAY1_TRIGGER + timedelta(minutes=1),
        ended_at=DAY1_TRIGGER + timedelta(minutes=12),
    )
    await _tool_pair(
        env,
        run_id=run_id,
        call_id="call-day1",
        name="mcp__ashare-arena__emotion_get",
        at=DAY1_TRIGGER + timedelta(minutes=2),
        as_of=DAY1_TRIGGER,
    )
    await _output(
        env,
        run_id=run_id,
        slug="premarket-note-day1",
        created_at=DAY1_TRIGGER + timedelta(minutes=10),
    )

    await _online(env, at=DAY1_TRIGGER + timedelta(minutes=19))
    fact = await _list(env, now=DAY1_TRIGGER + timedelta(minutes=20))
    day1 = _occurrence(fact, at=DAY1_TRIGGER)
    assert day1["status"] == FulfillmentStatus.FULFILLED.value
    assert day1["verified"] is True
    assert day1["run_ids"] == [run_id]
    assert day1["tool_call_ids"] == ["call-day1"]
    assert len(day1["artifact_ids"]) == 1
    # 下一次仍是独立实例，不能拿 day1 的证据冒充。
    assert _occurrence(fact, at=DAY2_TRIGGER)["status"] == FulfillmentStatus.PENDING.value
    assert fact["items"][0]["source_message"]["content"].startswith("每个交易日盘前")

    # 第二天派发：day1 已完成，day2 只发自己的事件；旧证据不改写新结果。
    assert await _dispatch(env, now=DAY2_TRIGGER) == 1
    rows = await _agenda_rows(env.agent_id)
    assert len(rows) == 3
    day2 = next(row for row in rows if row["due_at"] == DAY2_TRIGGER)
    assert day2["trigger_event_id"] != rows[0]["trigger_event_id"]
    await _online(env, at=DAY2_TRIGGER + timedelta(minutes=4))
    fact = await _list(env, now=DAY2_TRIGGER + timedelta(minutes=5))
    assert _occurrence(fact, at=DAY1_TRIGGER)["status"] == FulfillmentStatus.FULFILLED.value
    assert _occurrence(fact, at=DAY2_TRIGGER)["status"] in {
        FulfillmentStatus.DUE.value,
        FulfillmentStatus.DUE_SOON.value,
    }


async def test_owner_granted_self_built_script_is_verified_from_shell_events(
    env: Env,
) -> None:
    """自建工具不是内置 MCP：授权名 + `python tools/<name>.py` 才归一成该工具。

    真实 listener 的 `tool_result` 没有 name（`transport.py:_result_event`），
    工具名只能从同一 call_id 的 `tool_call.input.command` 还原。
    """
    await _grant(env, "emotion_probe")
    await _online(env, at=DAY1 - timedelta(seconds=10))
    created = await _create(
        env,
        now=DAY1,
        due_at=DAY1_TRIGGER,
        tools=["emotion_probe"],
        artifacts=["note"],
    )
    assert created["scheduled"] is True
    assert await _dispatch(env, now=DAY1_TRIGGER) == 1
    rows = await _agenda_rows(env.agent_id)
    run_id = await _run(
        env,
        trigger_event_id=int(rows[0]["trigger_event_id"]),
        started_at=DAY1_TRIGGER + timedelta(minutes=1),
        ended_at=DAY1_TRIGGER + timedelta(minutes=12),
    )
    await _tool_pair(
        env,
        run_id=run_id,
        call_id="call-self-built",
        name="Bash",
        provider="claude",
        tool_input={"command": "python tools/emotion_probe.py --date 2026-12-15"},
        at=DAY1_TRIGGER + timedelta(minutes=2),
        as_of=DAY1_TRIGGER,
    )
    # 同一 run 的另一个 Bash 调用（未授权脚本）：结果事件同样没有 name，
    # 不能借给 `emotion_probe`，也不能把它的 call_id 记到本次承诺上。
    await _tool_pair(
        env,
        run_id=run_id,
        call_id="call-other-script",
        name="Bash",
        provider="claude",
        tool_input={"command": "python tools/other_probe.py"},
        at=DAY1_TRIGGER + timedelta(minutes=3),
        as_of=DAY1_TRIGGER,
    )
    await _output(
        env,
        run_id=run_id,
        slug="self-built-note",
        created_at=DAY1_TRIGGER + timedelta(minutes=10),
    )
    await _online(env, at=DAY1_TRIGGER + timedelta(minutes=19))
    fact = await _list(env, now=DAY1_TRIGGER + timedelta(minutes=20))
    occurrence = _occurrence(fact, at=DAY1_TRIGGER)
    assert occurrence["status"] == FulfillmentStatus.FULFILLED.value
    assert occurrence["verified"] is True
    assert occurrence["tool_call_ids"] == ["call-self-built"]
    assert occurrence["run_ids"] == [run_id]


async def test_wrong_tool_stale_data_and_foreign_artifact_are_not_fulfilled(
    env: Env,
) -> None:
    await _online(env, at=DAY1 - timedelta(seconds=10))
    created = await _create(
        env,
        now=DAY1,
        due_at=DAY1_TRIGGER,
        tools=["emotion_get"],
        artifacts=["note"],
    )
    await _dispatch(env, now=DAY1_TRIGGER)
    rows = await _agenda_rows(env.agent_id)
    trigger = int(rows[0]["trigger_event_id"])
    run_id = await _run(
        env,
        trigger_event_id=trigger,
        started_at=DAY1_TRIGGER + timedelta(minutes=1),
        ended_at=DAY1_TRIGGER + timedelta(minutes=15),
    )
    # 同名但错误工具、过期 as_of：都不算本次有效数据。
    await _tool_pair(
        env,
        run_id=run_id,
        call_id="call-wrong",
        name="mcp__ashare-arena__quote_get",
        at=DAY1_TRIGGER + timedelta(minutes=2),
        as_of=DAY1_TRIGGER - timedelta(days=3),
    )
    # 产物属于别的 run（伪关联），按 run_id 查不到。
    await _output(
        env,
        run_id=run_id + 99999,
        slug="foreign-note",
        created_at=DAY1_TRIGGER + timedelta(minutes=5),
    )
    fact = await _list(env, now=DAY1_TRIGGER + timedelta(minutes=20))
    occurrence = _occurrence(fact, at=DAY1_TRIGGER)
    assert occurrence["status"] != FulfillmentStatus.FULFILLED.value
    assert occurrence["verified"] is False
    assert occurrence["artifact_ids"] == []
    assert created["commitment"]["commitment_id"] == fact["items"][0]["commitment"]["commitment_id"]


async def test_expired_offline_is_unproven_not_fake_missed_or_done(env: Env) -> None:
    created = await _create(env, now=DAY1, due_at=DAY1_TRIGGER)
    await _dispatch(env, now=DAY1_TRIGGER)
    # 没有 bridge_channel 心跳 = 确实无法核实，不能伪造「没跑」或「完成」。
    fact = await _list(env, now=DAY1_TRIGGER + timedelta(hours=2))
    occurrence = _occurrence(fact, at=DAY1_TRIGGER)
    assert occurrence["status"] == FulfillmentStatus.UNPROVEN.value
    assert "commitment.listener_offline" in occurrence["reasons"]
    assert created["scheduled"] is True


async def test_cancel_and_reschedule_converge_future_rows_and_enforce_scope(
    env: Env,
) -> None:
    created = await _create(
        env, now=DAY1, due_at=DAY1_TRIGGER, cadence=Cadence.EVERY_TRADING_DAY
    )
    commitment_id = created["commitment"]["commitment_id"]
    async with session_scope() as session:
        repo = SqlAgentRepository(session)
        evidence = SqlCommitmentEvidenceRepository(session)
        with pytest.raises(NotFound):
            await CancelCommitment(repo, evidence).execute(
                commitment_id=commitment_id,
                agent_id=env.agent_id,
                owner_user_id=uuid.uuid4(),
            )
    # 跨 owner 取消不生效，行仍在。
    assert len(await _agenda_rows(env.agent_id)) == 1

    async with session_scope() as session:
        repo = SqlAgentRepository(session)
        fact = await RescheduleCommitment(
            repo,
            SqlCommitmentEvidenceRepository(session),
            CreateCommitment(repo),
        ).execute(
            commitment_id=commitment_id,
            agent_id=env.agent_id,
            owner_user_id=OWNER_ID,
            room_id=None,
            title="改到 12-16 盘前看情绪",
            due_at=DAY2_TRIGGER,
            cadence=Cadence.ONCE,
            execution_window=timedelta(hours=1),
            required_tools=["emotion_get"],
            required_artifacts=["note"],
            now=DAY1,
        )
        await session.commit()
    rows = await _agenda_rows(env.agent_id)
    assert [row["due_at"] for row in rows] == [DAY2_TRIGGER]
    assert rows[0]["commitment_id"] != commitment_id
    assert fact["commitment"]["commitment_id"] == rows[0]["commitment_id"]

    async with session_scope() as session:
        old = await SqlAgentRepository(session).get_commitment(commitment_id)
    assert old is not None and old.superseded_by == fact["commitment"]["commitment_id"]

    async with session_scope() as session:
        await CancelCommitment(
            SqlAgentRepository(session), SqlCommitmentEvidenceRepository(session)
        ).execute(
            commitment_id=fact["commitment"]["commitment_id"],
            agent_id=env.agent_id,
            owner_user_id=OWNER_ID,
        )
        await session.commit()
    assert await _agenda_rows(env.agent_id) == []
    fact = await _list(env, now=DAY1)
    assert fact["items"][0]["scheduled"] is False
    # 另一个 owner 读不到这条承诺。
    other = await _list(env, now=DAY1, owner=uuid.uuid4())
    assert other["items"] == []


async def test_reschedule_with_identical_fields_does_not_supersede_itself(
    env: Env,
) -> None:
    created = await _create(env, now=DAY1, due_at=DAY1_TRIGGER)
    commitment_id = created["commitment"]["commitment_id"]

    fact = await _reschedule(env, commitment_id=commitment_id, now=DAY1, due_at=DAY1_TRIGGER)

    # 幂等键相同 → 新 id 就是旧 id；不能再 supersede 自己把承诺和议程一起弄没。
    assert fact["commitment"]["commitment_id"] == commitment_id
    assert fact["unchanged"] is True
    assert fact["superseded"] is None
    rows = await _agenda_rows(env.agent_id)
    assert len(rows) == 1 and rows[0]["status"] == "pending"
    async with session_scope() as session:
        stored = await SqlAgentRepository(session).get_commitment(commitment_id)
    assert stored is not None and stored.superseded_by is None
    item = _item(await _list(env, now=DAY1), commitment_id=commitment_id)
    assert item["scheduled"] is True


async def test_reschedule_keeps_original_reply_evidence(env: Env) -> None:
    reply_id = await _chat(env, role="agent", content="我先安排到 12-15 盘前")
    created = await _create(env, now=DAY1, due_at=DAY1_TRIGGER, reply_message_id=reply_id)
    commitment_id = created["commitment"]["commitment_id"]

    fact = await _reschedule(env, commitment_id=commitment_id, now=DAY1, due_at=DAY2_TRIGGER)

    assert fact["commitment"]["commitment_id"] != commitment_id
    # 改期没传新答复时沿用原答复：旧承诺被替代，答复证据不能跟着丢。
    assert fact["commitment"]["reply_message_id"] == reply_id


async def test_revoke_blocks_dispatch_and_discards_queued_wake(env: Env) -> None:
    await _subscribe(env, on=["agent.agenda_due"])
    await _grant(env, "local_notes")
    created = await _create(
        env,
        now=DAY1,
        due_at=DAY1_TRIGGER,
        cadence=Cadence.EVERY_TRADING_DAY,
        tools=["local_notes"],
    )
    assert created["scheduled"] is True
    assert await _dispatch(env, now=DAY1_TRIGGER) == 1
    assert await _wake_statuses(env) == ["queued"]

    fact = await _revoke(env, "local_notes")

    # 已投未认领的唤醒被撤掉；再授权前不会按旧授权唤起。
    assert fact["discarded_wakes"] == 1
    assert await _wake_statuses(env) == ["skipped"]
    assert await _dispatch(env, now=DAY2_TRIGGER) == 0
    rows = await _agenda_rows(env.agent_id)
    # DAY1 已派发（due 留作证据），DAY2 被撤权拦下（done、无 trigger），DAY3 保留节律。
    assert [row["status"] for row in rows] == ["due", "done", "pending"]
    assert rows[1]["trigger_event_id"] is None
    occurrence = _occurrence(
        await _list(env, now=DAY2_TRIGGER + timedelta(minutes=5)),
        at=DAY2_TRIGGER,
    )
    assert occurrence["status"] == "invalid"


async def test_cancel_between_dispatch_and_claim_discards_queued_wake(
    env: Env,
) -> None:
    await _subscribe(env, on=["agent.agenda_due"])
    created = await _create(env, now=DAY1, due_at=DAY1_TRIGGER)
    commitment_id = created["commitment"]["commitment_id"]
    assert await _dispatch(env, now=DAY1_TRIGGER) == 1
    assert await _wake_statuses(env) == ["queued"]

    async with session_scope() as session:
        await CancelCommitment(
            SqlAgentRepository(session), SqlCommitmentEvidenceRepository(session)
        ).execute(
            commitment_id=commitment_id,
            agent_id=env.agent_id,
            owner_user_id=OWNER_ID,
            now=DAY1_TRIGGER + timedelta(minutes=1),
        )
        await session.commit()

    # 事件已经投出但还没被认领：取消要把这条唤醒一起撤掉，不能让 agent 照旧跑一轮。
    assert await _wake_statuses(env) == ["skipped"]


async def test_reschedule_never_repoints_to_a_terminal_twin(env: Env) -> None:
    first = await _create(env, now=DAY1, due_at=DAY1_TRIGGER)
    first_id = first["commitment"]["commitment_id"]
    async with session_scope() as session:
        await CancelCommitment(
            SqlAgentRepository(session), SqlCommitmentEvidenceRepository(session)
        ).execute(
            commitment_id=first_id,
            agent_id=env.agent_id,
            owner_user_id=OWNER_ID,
            now=DAY1,
        )
        await session.commit()
    second = await _create(env, now=DAY1, due_at=DAY1_TRIGGER, title="另一条盘前任务")
    second_id = second["commitment"]["commitment_id"]
    assert second_id != first_id

    # 改期到与「已取消的那条」完全相同的内容：幂等键命中终态记录，不能把第二条
    # supersede 到一个已取消的 id 上（否则两条都从活动列表消失）。
    with pytest.raises(Conflict):
        await _reschedule(env, commitment_id=second_id, now=DAY1, due_at=DAY1_TRIGGER)
    async with session_scope() as session:
        stored = await SqlAgentRepository(session).get_commitment(second_id)
    assert stored is not None and stored.superseded_by is None


async def test_weekend_anchor_rolls_daily_commitment_to_next_trading_day(
    env: Env,
) -> None:
    friday = datetime(2026, 12, 18, 9, 0, tzinfo=CN_TZ)
    saturday = datetime(2026, 12, 19, 9, 30, tzinfo=CN_TZ)
    monday = datetime(2026, 12, 21, 9, 30, tzinfo=CN_TZ)
    created = await _create(env, now=friday, due_at=saturday, cadence=Cadence.EVERY_TRADING_DAY)
    assert created["scheduled"] is True
    rows = await _agenda_rows(env.agent_id)
    assert [row["due_at"] for row in rows] == [monday]
    # 周六不派发，也不凭空补一行；周一才是下一次真实触发。
    assert await _dispatch(env, now=saturday) == 0
    assert [row["due_at"] for row in await _agenda_rows(env.agent_id)] == [monday]


async def test_ordinary_agenda_regression_keeps_old_dispatch_behavior(env: Env) -> None:
    async with session_scope() as session:
        agenda_id = (
            await session.execute(
                text(
                    "insert into agenda_item "
                    "(agent_id, kind, question, due_at, priority, status, created_by) "
                    "values (:agent, 'plan', '普通盘前计划', :due, 2, 'pending', 'agent') "
                    "returning id"
                ),
                {"agent": env.agent_id, "due": DAY1_TRIGGER},
            )
        ).scalar_one()
        await session.commit()
    assert await _dispatch(env, now=DAY1_TRIGGER) == 1
    rows = await _agenda_rows(env.agent_id)
    assert rows[0]["id"] == agenda_id
    assert rows[0]["status"] == "due"
    assert rows[0]["commitment_id"] is None
    assert rows[0]["trigger_event_id"] is not None
    # 普通议程没有 required_tools / cadence，不进入承诺履约判定。
    fact = await _list(env, now=DAY1_TRIGGER + timedelta(minutes=1))
    assert fact["items"] == []


async def test_one_run_cannot_borrow_evidence_for_another_occurrence(env: Env) -> None:
    """同一轮 / 同一批里若干触发共用一个 run 时，工具与产物只归它的根触发。

    认领层把 `agent.agenda_due` 当独立唤醒，但运行层仍可能承载多个触发（批次根 +
    成员）。`run_record.trigger_event_id` 只记根；另一条承诺实例没有自己的 run，
    即使同一轮真调了同名工具、写了同种产物，也不能借来算完成。
    """
    await _online(env, at=DAY1 - timedelta(seconds=10))
    first = await _create(env, now=DAY1, due_at=DAY1_TRIGGER)
    second = await _create(
        env,
        now=DAY1,
        due_at=DAY1_TRIGGER,
        title="盘前再看一眼板块资金，并写一条盘前笔记",
    )
    first_id = first["commitment"]["commitment_id"]
    second_id = second["commitment"]["commitment_id"]

    assert await _dispatch(env, now=DAY1_TRIGGER) == 2
    rows = await _agenda_rows(env.agent_id)
    triggers = {
        str(row["commitment_id"]): int(row["trigger_event_id"]) for row in rows
    }
    assert set(triggers) == {first_id, second_id}
    assert triggers[first_id] != triggers[second_id]

    run_id = await _run(
        env,
        trigger_event_id=triggers[first_id],
        started_at=DAY1_TRIGGER + timedelta(minutes=1),
        ended_at=DAY1_TRIGGER + timedelta(minutes=12),
    )
    await _tool_pair(
        env,
        run_id=run_id,
        call_id="call-shared-turn",
        name="mcp__ashare-arena__emotion_get",
        at=DAY1_TRIGGER + timedelta(minutes=2),
        as_of=DAY1_TRIGGER,
    )
    await _output(
        env,
        run_id=run_id,
        slug="premarket-note-shared-turn",
        created_at=DAY1_TRIGGER + timedelta(minutes=10),
    )

    fact = await _list(env, now=DAY1_TRIGGER + timedelta(minutes=20))
    owner = _item(fact, commitment_id=first_id)
    other = _item(fact, commitment_id=second_id)
    assert owner["occurrences"][0]["status"] == FulfillmentStatus.FULFILLED.value
    assert owner["occurrences"][0]["tool_call_ids"] == ["call-shared-turn"]
    assert len(owner["occurrences"][0]["artifact_ids"]) == 1

    borrowed = other["occurrences"][0]
    assert borrowed["status"] != FulfillmentStatus.FULFILLED.value
    assert borrowed["verified"] is False
    assert borrowed["run_ids"] == []
    assert borrowed["tool_call_ids"] == []
    assert borrowed["artifact_ids"] == []


async def test_expired_history_is_not_replayed_and_late_same_tool_does_not_count(
    env: Env,
) -> None:
    """静默 / 停机跨过执行窗：只收尾不补投；事后同名工具与 agenda_done 都不算执行。"""
    created = await _create(env, now=DAY1, due_at=DAY1_TRIGGER)
    commitment_id = created["commitment"]["commitment_id"]
    expired_at = DAY1_TRIGGER + timedelta(hours=2)

    # 超过执行窗才扫到：不重放旧动作，也不补投事件。
    assert await _dispatch(env, now=expired_at) == 0
    rows = await _agenda_rows(env.agent_id)
    assert len(rows) == 1
    assert rows[0]["status"] == "done"
    assert rows[0]["trigger_event_id"] is None

    # 之后另一个触发跑了同名工具、写了同种产物：没有持久化引用，不能归到这次承诺。
    late_run = await _run(
        env,
        trigger_event_id=10_000_000 + int(rows[0]["id"]),
        started_at=expired_at + timedelta(minutes=1),
        ended_at=expired_at + timedelta(minutes=5),
    )
    await _tool_pair(
        env,
        run_id=late_run,
        call_id="call-late-same-tool",
        name="mcp__ashare-arena__emotion_get",
        at=expired_at + timedelta(minutes=2),
        as_of=expired_at,
    )
    await _output(
        env,
        run_id=late_run,
        slug="premarket-note-late",
        created_at=expired_at + timedelta(minutes=3),
    )
    async with session_scope() as session:
        await session.execute(
            text("update agenda_item set status = 'done', dispatched_at = :at where id = :id"),
            {"id": rows[0]["id"], "at": DAY1_TRIGGER},
        )
        await session.commit()

    await _online(env, at=expired_at - timedelta(seconds=10))
    fact = await _list(env, now=expired_at)
    occurrence = _item(fact, commitment_id=commitment_id)["occurrences"][0]
    assert occurrence["status"] == FulfillmentStatus.MISSED.value
    assert occurrence["verified"] is False
    assert occurrence["run_ids"] == []
    assert occurrence["tool_call_ids"] == []
    assert occurrence["artifact_ids"] == []
    # 超窗是系统自动收尾（写 auto_closed_at），不是 agent 显式 agenda_done；
    # 事后改 done / 补工具都不能把它变成完成声明或核验成功。
    assert "agenda_done" not in occurrence["claims"]
    assert REASON_AGENDA_DONE_NOT_SUFFICIENT not in occurrence["reasons"]


async def test_output_edits_never_clear_or_steal_original_run(env: Env) -> None:
    """产物的 run 归属只在首次落库时绑定：改可见性/正文都不能抹掉或继承。"""
    async with session_scope() as session:
        repo = SqlAgentRepository(session)
        content = "盘前情绪 51.2"
        created, action = await repo.write_output(
            agent_id=env.agent_id,
            kind="note",
            title="盘前笔记",
            slug="attribution-note",
            content_md=content,
            content_sha256="a" * 64,
            content_path=None,
            source_path=None,
            visibility="private",
            room_id=None,
            as_of=DAY1_TRIGGER,
            trace_id=None,
            size_bytes=len(content.encode("utf-8")),
            run_id=101,
        )
        assert action == "created" and created is not None
        assert created.run_id == 101

        # owner 改可见性（无当前运行）不能把归属清空。
        kept, action = await repo.write_output(
            agent_id=env.agent_id,
            kind="note",
            title="盘前笔记",
            slug="attribution-note",
            content_md=content,
            content_sha256="a" * 64,
            content_path=None,
            source_path=None,
            visibility="owner",
            room_id=None,
            as_of=DAY1_TRIGGER,
            trace_id=None,
            size_bytes=len(content.encode("utf-8")),
            run_id=None,
        )
        assert action == "unchanged" and kept is not None
        assert kept.run_id == 101

        # 后续无关 run 改了正文，也不能把旧产物挂到自己名下。
        changed = content + "（补充）"
        later, action = await repo.write_output(
            agent_id=env.agent_id,
            kind="note",
            title="盘前笔记",
            slug="attribution-note",
            content_md=changed,
            content_sha256="b" * 64,
            content_path=None,
            source_path=None,
            visibility="owner",
            room_id=None,
            as_of=DAY1_TRIGGER + timedelta(minutes=30),
            trace_id=None,
            size_bytes=len(changed.encode("utf-8")),
            run_id=202,
        )
        assert action == "updated" and later is not None
        assert later.run_id == 101
        await session.commit()


async def test_quiet_hours_0730_is_missed_without_replay_and_next_day_persisted(
    env: Env,
) -> None:
    """07:30 落在静默期：不叫醒、不伪造完成；过截止后只标 missed，下一天已铺好。"""
    quiet_start = datetime(2026, 12, 15, 6, 0, tzinfo=CN_TZ)
    premarket = datetime(2026, 12, 15, 7, 30, tzinfo=CN_TZ)
    next_premarket = datetime(2026, 12, 16, 7, 30, tzinfo=CN_TZ)
    expired = premarket + timedelta(hours=1, minutes=1)
    await _subscribe(
        env,
        on=["agent.agenda_due"],
        budget={"quiet_hours": [23, 8]},
    )
    created = await _create(
        env,
        now=quiet_start,
        due_at=premarket,
        cadence=Cadence.EVERY_TRADING_DAY,
        title="静默期盘前情绪",
    )
    commitment_id = created["commitment"]["commitment_id"]
    assert created["scheduled"] is True
    await _online(env, at=premarket + timedelta(seconds=30))

    assert await _dispatch(env, now=premarket) == 1
    assert await _wake_count(env) == 0

    rows = await _agenda_rows(env.agent_id)
    current = next(row for row in rows if row["commitment_id"])
    following = next(
        row for row in rows if row["commitment_id"] and row["id"] != current["id"]
    )
    # 事件已派发但没唤醒：议程停在 due，等下一次普通唤醒补看时由 agent 收尾。
    assert current["status"] == "due"
    assert current["trigger_event_id"] is not None
    assert following["status"] == "pending"
    assert following["due_at"] == next_premarket
    payload = await _event_payload(current["trigger_event_id"])
    assert payload["commitment_id"] == commitment_id
    assert payload["agenda_id"] == current["id"]

    # 下一个普通唤醒之前：仍可行动，但不能说已兑现（没有 run / 工具 / 产物）。
    before = _occurrence(
        await _list(env, now=premarket + timedelta(minutes=1)), at=premarket
    )
    assert before["status"] == FulfillmentStatus.DUE.value
    assert before["actionable"] is True
    assert before["verified"] is False
    assert before["run_ids"] == []

    # 过了执行截止：静默补看只解释，不重放动作；下一次已持久化。
    await _online(env, at=expired - timedelta(seconds=10))
    after = _occurrence(await _list(env, now=expired), at=premarket)
    assert after["status"] == FulfillmentStatus.MISSED.value
    assert after["actionable"] is False
    assert after["replay_allowed"] is False
    assert after["verified"] is False
    assert after["next_occurrence_at"] is not None
    assert datetime.fromisoformat(after["next_occurrence_at"]) == next_premarket
    assert await _wake_count(env) == 0
