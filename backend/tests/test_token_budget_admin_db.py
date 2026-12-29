"""成本视图（item 111 / S1）：后台看得到「某 agent 今天烧了多少、还剩多少」。

真库 + 真 SQL：两列（实测 / 未计量估算）的分开统计、剩余额度、上限来源（policy 还是
全局默认）都只有跑真语句才看得见。用临时 agent（唯一名字）建数据，teardown 全清，
不碰种子 agent 的额度——把测试数据写进 `agent 3` 会直接改掉真实预算。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from typing import Any, NamedTuple
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.agent.api.admin_agent_routes import admin_agent_cost, admin_agent_runs, admin_cost_overview
from app.shared.events.domain.usage import TokenUsage
from app.shared.infra.db import session_scope
from tests.identity_fixtures import agent_uuid

pytestmark = pytest.mark.asyncio(loop_scope="session")
CN = timezone(timedelta(hours=8))


class Fixture(NamedTuple):
    agent_id: UUID
    principal_id: UUID
    measured_run: int
    unmeasured_run: int
    skipped_wake: int


async def _create_agent() -> Fixture:
    """临时 agent + 一条实测运行账 + 一条未计量运行账 + 一条被预算挡掉的唤醒。"""
    from app.shared.events.infrastructure.sql_store import SqlEventStore

    tag = f"item111-{uuid.uuid4().hex[:10]}"
    today = datetime.now(CN).replace(hour=1, minute=0, second=0, microsecond=0)
    async with session_scope() as session:
        principal_id = (
            (
                await session.execute(
                    text(
                        "INSERT INTO principal (kind, display_name) "
                        "VALUES ('agent', :tag) RETURNING id"
                    ),
                    {"tag": tag},
                )
            ).scalar_one()
        )
        agent_id = (
            (
                await session.execute(
                    text(
                        "INSERT INTO agent (principal_id, name, role, memory_namespace, status) "
                        "VALUES (:pid, :name, '稳健打板手', :ns, 'active') RETURNING id"
                    ),
                    {"pid": principal_id, "name": tag, "ns": f"agent.{tag}"},
                )
            ).scalar_one()
        )
        await session.execute(
            text(
                "INSERT INTO wake_policy (agent_id, budget) "
                "VALUES (:aid, '{\"max_tokens_per_day\": 1000}'::jsonb)"
            ),
            {"aid": agent_id},
        )
        store = SqlEventStore(session)
        measured = await store.open_run(
            agent_id=agent_id, session_id=f"wake:{tag}-m", origin="schedule", access="held"
        )
        await store.close_run(
            measured.id,
            state="ok",
            outcome="acted",
            usage=TokenUsage(
                input=300, output=60, cache_read=80, cache_write=20,
                measured=True, source="claude-result",
            ),
        )
        unmeasured = await store.open_run(
            agent_id=agent_id, session_id=f"wake:{tag}-u", origin="schedule", access="held"
        )
        await store.close_run(unmeasured.id, state="ok", outcome="noop")
        await session.execute(
            text(
                "UPDATE run_record SET started_at = :ts, ended_at = :ts "
                "WHERE id = ANY(:ids)"
            ),
            {"ts": today, "ids": [measured.id, unmeasured.id]},
        )
        event_id = int(
            (
                await session.execute(
                    text(
                        "INSERT INTO event (type, severity, subject_type, subject_id, payload, "
                        "dedupe_key, origin, trace_id, as_of, created_at) "
                        "VALUES ('agent.self_trigger', 2, 'agent', :subject, '{}'::jsonb, "
                        ":dedupe, 'agent:1', :trace, :ts, :ts) RETURNING id"
                    ),
                    {
                        "subject": str(agent_id),
                        "dedupe": f"item111-{tag}-skipped",
                        "trace": f"trace-{tag}",
                        "ts": today,
                    },
                )
            ).scalar_one()
        )
        skipped = int(
            (
                await session.execute(
                    text(
                        "INSERT INTO wake_queue (agent_id, event_id, priority, status, created_at) "
                        "VALUES (:aid, :eid, 2, 'skipped', :ts) RETURNING id"
                    ),
                    {"aid": agent_id, "eid": event_id, "ts": today},
                )
            ).scalar_one()
        )
        await session.commit()
    return Fixture(
        agent_id=agent_id,
        principal_id=principal_id,
        measured_run=measured.id,
        unmeasured_run=unmeasured.id,
        skipped_wake=skipped,
    )


async def _drop(fixture: Fixture) -> None:
    async with session_scope() as session:
        for sql, params in [
            ("DELETE FROM run_record WHERE agent_id = :aid", {"aid": fixture.agent_id}),
            (
                "DELETE FROM wake_queue WHERE agent_id = :aid",
                {"aid": fixture.agent_id},
            ),
            (
                "DELETE FROM event WHERE subject_type = 'agent' AND subject_id = :sid",
                {"sid": str(fixture.agent_id)},
            ),
            (
                "DELETE FROM wake_policy WHERE agent_id = :aid",
                {"aid": fixture.agent_id},
            ),
            ("DELETE FROM agent WHERE id = :aid", {"aid": fixture.agent_id}),
            ("DELETE FROM principal WHERE id = :pid", {"pid": fixture.principal_id}),
        ]:
            await session.execute(text(sql), params)
        await session.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def fixture() -> AsyncIterator[Fixture]:
    built = await _create_agent()
    try:
        yield built
    finally:
        await _drop(built)


def _fact(response: dict[str, Any]) -> dict[str, Any]:
    assert response["code"] == 0, response
    return response["data"]


async def test_agent_cost_view_shows_measured_unmeasured_and_remaining(
    fixture: Fixture,
) -> None:
    """一次真实查询：实测 460 + 未计量估算，剩余额度按两者的和算。"""
    # 直接调路由函数（本仓库后台用例的既有姿势）：`admin` 只作鉴权依赖占位，
    # `Query(...)` 默认值不被 FastAPI 注入时必须显式传，否则拿到的是 Query 对象
    fact = _fact(
        await admin_agent_cost(None, fixture.agent_id, days=7)  # type: ignore[arg-type]
    )

    today = fact["today"]
    assert today["runs"] == 2
    assert today["measured_runs"] == 1
    assert today["measured_tokens"] == 460
    assert today["unmeasured_runs"] == 1
    assert today["unmeasured_tokens"] > 0
    assert today["total_tokens"] == today["measured_tokens"] + today["unmeasured_tokens"]
    # 有未计量轮次时整体不能被当成「精确值」
    assert today["measured"] is False
    assert today["skipped_wakes"] == 1
    for key, expected in {
        "token_input": 300, "token_output": 60,
        "token_cache_read": 80, "token_cache_write": 20,
    }.items():
        assert today[key] == expected
        assert fact["days"][-1][key] == expected

    # 该 agent 的 wake_policy 里写了 max_tokens_per_day=1000 → 上限来源是 policy
    assert fact["limits"]["agent_day_source"] == "policy"
    assert fact["limits"]["max_agent_tokens_per_day"] == 1000
    assert fact["remaining"]["agent_day"] == max(0, 1000 - today["total_tokens"])
    assert fact["days"][-1]["date"] == fact["day"]
    assert fact["days"][-1]["total_tokens"] == today["total_tokens"]


async def test_breakdown_uses_run_day_and_only_measured_runs(fixture: Fixture) -> None:
    yesterday = datetime.now(CN).replace(hour=1, minute=0, second=0, microsecond=0) - timedelta(days=1)
    async with session_scope() as session:
        await session.execute(
            text("UPDATE run_record SET started_at = :ts WHERE id = :id"),
            {"ts": yesterday, "id": fixture.measured_run},
        )
        await session.execute(
            text("UPDATE run_record SET token_input = 999 WHERE id = :id"),
            {"id": fixture.unmeasured_run},
        )
        await session.commit()
    fact = _fact(await admin_agent_cost(None, fixture.agent_id, days=7))  # type: ignore[arg-type]
    assert fact["today"]["measured_runs"] == 0
    assert fact["today"]["token_input"] == 0
    previous = next(day for day in fact["days"] if day["date"] == yesterday.date().isoformat())
    assert previous["token_input"] == 300
    assert previous["token_cache_read"] == 80


async def test_run_list_contains_detail_fields(fixture: Fixture) -> None:
    fact = _fact(await admin_agent_runs(None, fixture.agent_id, page=1, page_size=20))  # type: ignore[arg-type]
    run = next(item for item in fact["items"] if item["id"] == fixture.measured_run)
    assert run["token_input"] == 300
    assert run["token_output"] == 60
    assert run["token_cache_read"] == 80
    assert run["token_cache_write"] == 20
    assert run["failure_reason"] is None
    assert "last_heartbeat_at" in run
    assert run["started_at"] and run["ended_at"]


async def test_run_list_resolves_trigger_type_from_wake_session(fixture: Fixture) -> None:
    async with session_scope() as session:
        event_id = int((await session.execute(
            text(
                "INSERT INTO event (type, severity, subject_type, subject_id, payload, dedupe_key, "
                "origin, trace_id, as_of, created_at) VALUES "
                "('agent.agenda_due', 1, 'agent', :subject, '{}'::jsonb, :dedupe, "
                "'scheduler', :trace, now(), now()) RETURNING id"
            ),
            {
                "subject": str(fixture.agent_id),
                "dedupe": f"run-type-{uuid.uuid4().hex}",
                "trace": f"trace-{uuid.uuid4().hex}",
            },
        )).scalar_one())
        wake_id = int((await session.execute(
            text(
                "INSERT INTO wake_queue (agent_id, event_id, priority, status, created_at) "
                "VALUES (:agent_id, :event_id, 1, 'done', now()) RETURNING id"
            ),
            {"agent_id": fixture.agent_id, "event_id": event_id},
        )).scalar_one())
        await session.execute(
            text("UPDATE run_record SET session_id = :session_id WHERE id = :run_id"),
            {"session_id": f"wake:{wake_id}", "run_id": fixture.measured_run},
        )
        await session.commit()

    fact = _fact(await admin_agent_runs(None, fixture.agent_id, page=1, page_size=20))  # type: ignore[arg-type]
    run = next(item for item in fact["items"] if item["id"] == fixture.measured_run)
    assert run["event_type"] == "agent.agenda_due"


async def test_agent_cost_view_404_for_missing_agent() -> None:
    from app.shared.kernel.errors import NotFound

    with pytest.raises(NotFound):
        await admin_agent_cost(None, agent_uuid(10**9), days=7)  # type: ignore[arg-type]


async def test_overview_lists_agent_with_day_usage_and_limit(fixture: Fixture) -> None:
    """按实际分页查找测试 agent，UUID 的字典顺序与创建时间无关。"""
    async with session_scope() as session:
        total = int((await session.execute(text("SELECT count(*) FROM agent"))).scalar_one())
    page_size = 200
    mine = None
    for page in range(1, (total + page_size - 1) // page_size + 1):
        fact = _fact(await admin_cost_overview(None, page=page, page_size=page_size))  # type: ignore[arg-type]
        mine = next((row for row in fact["items"] if str(row["agent_id"]) == str(fixture.agent_id)), None)
        if mine is not None:
            break
    assert mine is not None
    assert mine["runs"] == 2
    assert mine["measured_tokens"] == 460
    assert mine["unmeasured_runs"] == 1
    assert mine["limit"] == 1000
    assert mine["remaining"] == max(0, 1000 - mine["total_tokens"])
    # 用量高的排前面：同页里不能出现「有消耗却排在 0 消耗后面」
    totals = [item["total_tokens"] for item in fact["items"]]
    assert totals == sorted(totals, reverse=True)


async def test_run_batch_outcomes_marks_terminal_members_unconfirmed(
    fixture: Fixture,
) -> None:
    """已终止唤醒的未确认批成员不能永远显示「待确认」（pending）。"""
    tag = uuid.uuid4().hex
    async with session_scope() as session:
        event_id = int((await session.execute(
            text(
                "INSERT INTO event (type, severity, subject_type, subject_id, payload, "
                "dedupe_key, origin, trace_id, as_of, created_at) "
                "VALUES ('market.news_flash', 2, 'agent', :subject, '{}'::jsonb, "
                ":dedupe, 'agent:1', :trace, now(), now()) RETURNING id"
            ),
            {
                "subject": str(fixture.agent_id),
                "dedupe": f"batch-{tag}",
                "trace": f"trace-{tag}",
            },
        )).scalar_one())
        wake_id = int((await session.execute(
            text(
                "INSERT INTO wake_queue "
                "(agent_id, event_id, priority, status, item_receipts, created_at) "
                "VALUES (:aid, :eid, 2, 'queued', true, now()) RETURNING id"
            ),
            {"aid": fixture.agent_id, "eid": event_id},
        )).scalar_one())
        await session.execute(
            text(
                "INSERT INTO news_batch_event (agent_id, event_id, wake_id, outcome) "
                "VALUES (:aid, :eid, :wid, NULL)"
            ),
            {"aid": fixture.agent_id, "eid": event_id, "wid": wake_id},
        )
        await session.execute(
            text("UPDATE run_record SET session_id = :sid WHERE id = :rid"),
            {"sid": f"wake:{wake_id}", "rid": fixture.unmeasured_run},
        )
        await session.commit()

    fact = _fact(await admin_agent_runs(None, fixture.agent_id, page=1, page_size=20))  # type: ignore[arg-type]
    run = next(item for item in fact["items"] if item["id"] == fixture.unmeasured_run)
    assert run["batch_outcomes"] == {"pending": 1}

    async with session_scope() as session:
        await session.execute(
            text("UPDATE wake_queue SET status = 'dead' WHERE id = :wid"),
            {"wid": wake_id},
        )
        await session.commit()

    fact = _fact(await admin_agent_runs(None, fixture.agent_id, page=1, page_size=20))  # type: ignore[arg-type]
    run = next(item for item in fact["items"] if item["id"] == fixture.unmeasured_run)
    assert run["batch_outcomes"] == {"unconfirmed": 1}
