"""选股 S4：一句话选股请求的真库端到端链路。

纯事件/渲染单测在 `tests/test_screen_request_events.py`；这里只测假表测不出来的东西：

1. `POST /screen/requests` → `human.screen_request` 落 `event` + 入 `wake_queue`（定向）；
2. agent 走 `screen_result_submit` 回传 parsed → 行状态/query/conditions 可读，
   `agent.screen_result` 落库但**不再唤醒**（`wake_agents=False`）、不写 `event_delivery`；
3. `screen-request-expire` 扫描把过期的 pending 置 expired（不删行）；
4. 幂等（client_request_id / 重复提交）、权限（404 防枚举）、422（DSL 不合法 / rejected 缺 unparsed）、
   限流（同 agent pending ≤5）、retry 生成新 request_id；
5. 审计 `screen.result.submit` 真的落 `audit_log`。

库不可用整个文件 skip（与 `conftest.api_client` 同口径）。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.agent.application.screen_requests import ExpireScreenRequests
from app.agent.infrastructure.screen_request_repository import SqlScreenRequestRepository
from app.identity.api.deps import require_agent, require_user
from app.identity.application.users import UserContext
from app.identity.domain.models import UserAccount as DomainUser
from app.shared.infra.db import session_scope
from tests.identity_fixtures import principal_uuid, user_uuid

LOOP_SCOPE = "session"
OWNER_ID = user_uuid(994111)
OTHER_ID = user_uuid(994112)
BASE_PRINCIPAL = 99411100
ACTOR = "test-screen-requests-db"

PARSED_QUERY: dict[str, Any] = {
    "where": {"field": "is_st", "op": "=", "value": False},
    "order_by": [{"field": "float_cap", "dir": "asc"}],
    "limit": 20,
}


class Env:
    def __init__(self, client: AsyncClient, ids: dict[str, int], holder: dict[str, Any]) -> None:
        self.client = client
        self.ids = ids
        self.holder = holder


def _user_ctx() -> UserContext:
    return UserContext(
        user=DomainUser(
            id=OWNER_ID,
            principal_id=OWNER_ID,
            username=ACTOR,
            display_name=ACTOR,
            status="active",
            last_login_at=None,
            created_at=None,  # type: ignore[arg-type]
        ),
        principal_id=OWNER_ID,
    )


def _other_user_ctx() -> UserContext:
    return UserContext(
        user=DomainUser(
            id=OTHER_ID,
            principal_id=OTHER_ID,
            username="other",
            display_name="other",
            status="active",
            last_login_at=None,
            created_at=None,  # type: ignore[arg-type]
        ),
        principal_id=OTHER_ID,
    )


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def env() -> AsyncIterator[Env]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1 from screen_request limit 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库/没迁移都只表示本机跑不了真库用例
        pytest.skip(f"选股请求真库用例需要 Postgres + alembic head：{exc}")

    from app.main import app

    suffix = uuid.uuid4().hex[:8]
    ids: dict[str, int] = {}
    async with session_scope() as session:
        for key, owner, status in (
            ("A", OWNER_ID, "active"),
            ("B", OTHER_ID, "active"),
            ("C", OWNER_ID, "paused"),
        ):
            row = await session.execute(
                text(
                    "insert into agent (principal_id, name, role, memory_namespace, "
                    "owner_user_id, status) "
                    "values (:principal, :name, 'tester', :ns, :owner, :status) returning id"
                ),
                {
                    "principal": principal_uuid(BASE_PRINCIPAL + len(ids)),
                    "name": f"screen-{key}-{suffix}",
                    "ns": f"screen-{suffix}-{key}",
                    "owner": owner,
                    "status": status,
                },
            )
            ids[key] = row.scalar_one()
        for key in ("A", "B"):
            await session.execute(
                text(
                    'insert into wake_policy (agent_id, "on", priority) '
                    "values (:agent_id, '[\"human.screen_request\"]'::jsonb, 0) "
                    'on conflict (agent_id) do update set "on" = excluded."on"'
                ),
                {"agent_id": ids[key]},
            )
        await session.commit()

    holder: dict[str, Any] = {"agent_id": ids["A"], "user_ctx": _user_ctx()}
    app.dependency_overrides[require_agent] = lambda: SimpleNamespace(
        agent=SimpleNamespace(id=holder["agent_id"]), principal=SimpleNamespace(id=1)
    )
    app.dependency_overrides[require_user] = lambda: holder["user_ctx"]
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield Env(client, ids, holder)
    finally:
        app.dependency_overrides.pop(require_agent, None)
        app.dependency_overrides.pop(require_user, None)
        async with session_scope() as session:
            agent_ids = list(ids.values())
            request_ids = (
                await session.execute(
                    text(
                        "select request_id::text from screen_request "
                        "where user_id in (:owner, :other) or agent_id = any(:agents)"
                    ),
                    {"owner": OWNER_ID, "other": OTHER_ID, "agents": agent_ids},
                )
            ).scalars().all()
            if request_ids:
                await session.execute(
                    text(
                        "delete from wake_queue where event_id in "
                        "(select id from event where subject_id = any(:request_ids))"
                    ),
                    {"request_ids": request_ids},
                )
                await session.execute(
                    text("delete from event where subject_id = any(:request_ids)"),
                    {"request_ids": request_ids},
                )
            await session.execute(
                text("delete from screen_request where agent_id = any(:agents)"),
                {"agents": agent_ids},
            )
            await session.execute(
                text("delete from wake_queue where agent_id = any(:agents)"),
                {"agents": agent_ids},
            )
            await session.execute(
                text("delete from event where dedupe_key like 'screen-%'")
            )
            await session.execute(
                text("delete from audit_log where action like 'screen.%'")
            )
            await session.execute(
                text("delete from wake_policy where agent_id = any(:agents)"),
                {"agents": agent_ids},
            )
            await session.execute(
                text("delete from agent where id = any(:agents)"), {"agents": agent_ids}
            )
            await session.commit()


def _data(response, *, status: int = 200) -> dict[str, Any]:
    body = response.json()
    assert response.status_code == status, body
    assert body["code"] == 0, body
    return body["data"]


def _fact(response, *, status: int = 200) -> dict[str, Any]:
    return _data(response, status=status)["fact"]


def _error(response, *, status: int) -> str:
    body = response.json()
    assert response.status_code == status, body
    return body["data"]["code"]


async def _create(env: Env, *, agent_key: str = "A", question: str = "找低估值") -> dict:
    response = await env.client.post(
        "/api/v1/screen/requests",
        json={"agent_id": str(env.ids[agent_key]), "question": question},
    )
    return _fact(response)


async def _submit(env: Env, request_id: str, body: dict[str, Any], *, agent_key: str = "A"):
    env.holder["agent_id"] = env.ids[agent_key]
    return await env.client.post(
        f"/api/v1/agent/screen/requests/{request_id}/result", json=body
    )


async def _db_one(sql: str, **params: Any) -> Any:
    async with session_scope() as session:
        return (await session.execute(text(sql), params)).first()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_create_wakes_agent_then_submit_parsed(env: Env) -> None:
    created = await _create(env, question="找流通市值最小的非 ST")
    request_id = created["request_id"]
    assert created["status"] == "pending"
    assert created["agent_id"] == str(env.ids["A"])
    assert created["conditions"] == []

    event_row = await _db_one(
        "select type, origin, severity, subject_id from event where dedupe_key = :key",
        key=f"screen-request:{request_id}",
    )
    assert event_row is not None
    assert event_row[0] == "human.screen_request"
    assert event_row[1] == f"human:{OWNER_ID}"
    assert event_row[2] == 0
    assert event_row[3] == str(env.ids["A"])

    queued = await _db_one(
        "select count(*) from wake_queue where agent_id = :agent and status = 'queued'",
        agent=env.ids["A"],
    )
    assert queued[0] == 1
    refs = await _db_one(
        "select event_id, wake_id from screen_request where request_id = :rid",
        rid=request_id,
    )
    assert refs[0] is not None and refs[1] is not None

    # agent 侧只能看到 pending，然后回传 parsed。
    env.holder["agent_id"] = env.ids["A"]
    pending = _fact(await env.client.get(f"/api/v1/screen/requests/{request_id}"))
    assert pending["status"] == "pending"

    response = await _submit(
        env,
        request_id,
        {
            "status": "parsed",
            "query": PARSED_QUERY,
            "conditions": [
                {
                    "text": "非 ST",
                    "field": "is_st",
                    "op": "=",
                    "value": False,
                }
            ],
            "unparsed": ["排序按流通市值从小到大"],
            "confidence": 0.9,
            "note": "只识别了过滤条件",
        },
    )
    submitted = _data(response)
    assert submitted["deduped"] is False
    fact = submitted["fact"]
    assert fact["status"] == "parsed"
    assert fact["query"] == PARSED_QUERY
    assert fact["conditions"][0]["field"] == "is_st"
    assert fact["conditions"][0]["label"]
    assert fact["unparsed"] == ["排序按流通市值从小到大"]

    # GET 以行状态为准：parsed + query/conditions 都可读。
    env.holder["user_ctx"] = _user_ctx()
    got = _fact(await env.client.get(f"/api/v1/screen/requests/{request_id}"))
    assert got["status"] == "parsed"
    assert got["query"] == PARSED_QUERY
    assert got["responded_at"] is not None
    assert got["agent_name"].startswith("screen-A-")

    result_event = await _db_one(
        "select origin, severity from event where dedupe_key = :key",
        key=f"screen-result:{request_id}",
    )
    assert result_event == (f"agent:{env.ids['A']}", 2)
    # wake_agents=False：结果事件不再入队，也不写 event_delivery。
    assert (
        await _db_one(
            "select count(*) from event_delivery where event_id in "
            "(select id from event where dedupe_key = :key)",
            key=f"screen-result:{request_id}",
        )
    )[0] == 0
    assert (
        await _db_one(
            "select result from audit_log where action = 'screen.result.submit' "
            "and subject_id = :rid",
            rid=request_id,
        )
    )[0] == "success"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_create_is_idempotent_by_client_request_id(env: Env) -> None:
    body = {
        "agent_id": str(env.ids["A"]),
        "question": "找低估值",
        "client_request_id": f"client-{uuid.uuid4().hex[:8]}",
    }
    first = _data(await env.client.post("/api/v1/screen/requests", json=body))
    second = _data(await env.client.post("/api/v1/screen/requests", json=body))
    assert second["fact"]["request_id"] == first["fact"]["request_id"]
    assert second["deduped"] is True
    events = await _db_one(
        "select count(*) from event where dedupe_key = :key",
        key=f"screen-request:{first['fact']['request_id']}",
    )
    assert events[0] == 1
    wakes = await _db_one(
        "select count(*) from wake_queue where event_id in "
        "(select id from event where dedupe_key = :key)",
        key=f"screen-request:{first['fact']['request_id']}",
    )
    assert wakes[0] == 1


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_duplicate_submit_same_content_is_deduped_but_changed_conflicts(env: Env) -> None:
    created = await _create(env)
    request_id = created["request_id"]
    body = {"status": "parsed", "query": PARSED_QUERY, "confidence": 0.8}
    first = _data(await _submit(env, request_id, body))
    again = _data(await _submit(env, request_id, body))
    assert again["deduped"] is True
    assert again["fact"]["status"] == "parsed"

    changed = {**body, "confidence": 0.5}
    assert _error(await _submit(env, request_id, changed), status=409) == (
        "screen.request_already_parsed"
    )
    events = await _db_one(
        "select count(*) from event where dedupe_key = :key",
        key=f"screen-result:{request_id}",
    )
    assert events[0] == 1
    assert first["deduped"] is False


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_permissions_are_404_not_403(env: Env) -> None:
    # 拿别人名下的 agent 建请求：404 agent.not_found（不暴露存在性）。
    response = await env.client.post(
        "/api/v1/screen/requests",
        json={"agent_id": str(env.ids["B"]), "question": "找低估值"},
    )
    assert _error(response, status=404) == "agent.not_found"

    # 非 active 的 agent 也不能接活。
    response = await env.client.post(
        "/api/v1/screen/requests",
        json={"agent_id": str(env.ids["C"]), "question": "找低估值"},
    )
    assert _error(response, status=422) == "agent.not_active"

    created = await _create(env)
    request_id = created["request_id"]

    # agent B 不能替 agent A 提交。
    assert _error(
        await _submit(env, request_id, {"status": "failed", "note": "x"}, agent_key="B"),
        status=404,
    ) == "screen.request_not_found"

    # 另一个用户 GET 不到（防枚举）。
    env.holder["user_ctx"] = _other_user_ctx()
    assert _error(
        await env.client.get(f"/api/v1/screen/requests/{request_id}"), status=404
    ) == "screen.request_not_found"
    env.holder["user_ctx"] = _user_ctx()

    # 列表只回自己的。
    listed = _fact(await env.client.get("/api/v1/screen/requests"))
    assert [row["request_id"] for row in listed["requests"]] == [request_id]


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_parsed_condition_view_keeps_field_reference(env: Env) -> None:
    """agent 回传 `close ≥ ma5` 这类条件时，视图要保留 expr，前端才能原样重建。"""
    created = await _create(env)
    request_id = created["request_id"]
    response = await _submit(
        env,
        request_id,
        {
            "status": "parsed",
            "query": {
                "where": {
                    "and": [
                        {"field": "close", "op": ">=", "expr": "ma5"},
                        {"field": "volume", "op": "<=", "expr": "vol_ma5", "value": 0.6},
                    ]
                }
            },
            "unparsed": [],
            "confidence": 0.8,
        },
    )
    first, second = _data(response)["fact"]["conditions"]
    assert (first["field"], first["expr"], first["value"]) == ("close", "ma5", 1.0)
    assert first["text"] == "收盘价 ≥ 5日均线"
    assert (second["expr"], second["value"]) == ("vol_ma5", 0.6)
    assert second["text"] == "成交量 ≤ 5日均量 × 0.6"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
@pytest.mark.parametrize(
    ("body", "code"),
    [
        (
            {"status": "parsed", "query": {"where": {"field": "nope", "op": "=", "value": 1}}},
            "screen.invalid_field",
        ),
        (
            {"status": "parsed", "query": {"where": {"field": "pe_ttm", "op": "contains", "value": 1}}},
            "screen.invalid_op",
        ),
        (
            {"status": "parsed", "query": {"where": {"field": "pe_ttm", "op": ">", "value": "abc"}}},
            "screen.type_mismatch",
        ),
        (
            {"status": "parsed", "query": {"where": {"expr": "ma(close,5)"}}},
            "screen.expr.invalid",
        ),
        ({"status": "rejected", "unparsed": []}, "screen.unparsed_required"),
        ({"status": "expired"}, "screen.status_invalid"),
    ],
)
async def test_invalid_results_are_422_and_leave_row_pending(
    env: Env, body: dict[str, Any], code: str
) -> None:
    created = await _create(env)
    request_id = created["request_id"]
    assert _error(await _submit(env, request_id, body), status=422) == code

    row = await _db_one(
        "select status, parsed from screen_request where request_id = :rid",
        rid=request_id,
    )
    assert row[0] == "pending"
    assert row[1] is None
    assert (
        await _db_one(
            "select count(*) from event where dedupe_key = :key",
            key=f"screen-result:{request_id}",
        )
    )[0] == 0


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_expired_pending_is_rejected_and_scanner_marks_expired(env: Env) -> None:
    created = await _create(env)
    request_id = created["request_id"]
    async with session_scope() as session:
        await session.execute(
            text(
                "update screen_request set expires_at = now() - interval '1 minute' "
                "where request_id = :rid"
            ),
            {"rid": request_id},
        )
        await session.commit()

    assert _error(
        await _submit(env, request_id, {"status": "rejected", "unparsed": ["看不懂"]}),
        status=409,
    ) == "screen.request_expired"
    row = await _db_one(
        "select status from screen_request where request_id = :rid", rid=request_id
    )
    assert row[0] == "expired"

    # 定时扫描：pending 且过期 → expired，不删行。
    stale = await _create(env)
    async with session_scope() as session:
        await session.execute(
            text(
                "update screen_request set expires_at = now() - interval '1 minute' "
                "where request_id = :rid"
            ),
            {"rid": stale["request_id"]},
        )
        await session.commit()
        count = await ExpireScreenRequests(SqlScreenRequestRepository(session)).execute()
    assert count >= 1
    row = await _db_one(
        "select status from screen_request where request_id = :rid",
        rid=stale["request_id"],
    )
    assert row[0] == "expired"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_pending_cap_and_retry(env: Env) -> None:
    for index in range(5):
        await _create(env, question=f"找低估值 {index}")
    response = await env.client.post(
        "/api/v1/screen/requests",
        json={"agent_id": str(env.ids["A"]), "question": "第 6 条"},
    )
    assert _error(response, status=429) == "screen.too_many_pending"

    # 先把第 1 条置过期，再 retry：新 request_id，旧行保持 expired。
    listed = _fact(await env.client.get("/api/v1/screen/requests"))
    first = listed["requests"][-1]
    async with session_scope() as session:
        await session.execute(
            text("update screen_request set status = 'expired' where request_id = :rid"),
            {"rid": first["request_id"]},
        )
        await session.commit()

    retried = _fact(
        await env.client.post(f"/api/v1/screen/requests/{first['request_id']}/retry")
    )
    assert retried["request_id"] != first["request_id"]
    assert retried["status"] == "pending"
    assert retried["retried_from"] == first["request_id"]
    assert (
        await _db_one(
            "select status from screen_request where request_id = :rid",
            rid=first["request_id"],
        )
    )[0] == "expired"
