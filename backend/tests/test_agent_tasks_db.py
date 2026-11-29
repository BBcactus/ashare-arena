"""agent 任务板真库链路（item 111 / S5）。

纯行为单测在 `tests/test_agent_tasks.py`；这里只测**假表测不出来的东西**：

1. 迁移真的建出了 `agent_task`，SQL 仓储的 JSONB/时间列/BigInteger 往返正常；
2. A 派单 → B 拒绝 → A 的 `task_list`（= 下次唤醒看到的状态）与 owner 面板都看到 declined；
3. accept/decline/assign 的审计真的落 `audit_log`；
4. **100 条任务 soak 的唤醒条数实测**：100 条派发只产生 1 条 `wake_queue`（P2 同类型
   合并），不是 100 条——这就是「无唤醒风暴」的量化口径。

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

from app.identity.api.deps import require_agent, require_user
from app.identity.application.users import UserContext
from app.identity.domain.models import UserAccount as DomainUser
from app.shared.events.domain.models import AccessLevel, access_for_origin
from app.shared.infra.db import session_scope
from tests.identity_fixtures import principal_uuid, user_uuid

LOOP_SCOPE = "session"
OWNER_ID = user_uuid(993111)
ACTOR = "test-agent-tasks-db"
BASE_PRINCIPAL = 99311100


class Env:
    def __init__(self, client: AsyncClient, ids: dict[str, int], holder: dict[str, int]) -> None:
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


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def env() -> AsyncIterator[Env]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1 from agent_task limit 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库/没迁移都只表示本机跑不了真库用例
        pytest.skip(f"任务板真库用例需要 Postgres + alembic head：{exc}")

    from app.main import app

    suffix = uuid.uuid4().hex[:8]
    ids: dict[str, int] = {}
    async with session_scope() as session:
        for index, key in enumerate(("A", "B", "C", "D")):
            row = await session.execute(
                text(
                    "insert into agent (principal_id, name, role, memory_namespace, owner_user_id) "
                    "values (:principal, :name, 'tester', :ns, :owner) returning id"
                ),
                {
                    "principal": principal_uuid(BASE_PRINCIPAL + index),
                    "name": f"task-{key}-{suffix}",
                    "ns": f"task-{suffix}-{key}",
                    "owner": OWNER_ID if key == "A" else None,
                },
            )
            ids[key] = row.scalar_one()
        # 目标 agent 默认会订 agent.task_assigned；测试里手动建 policy，避免走完整建号流程
        await session.execute(
            text(
                'insert into wake_policy (agent_id, "on", priority) '
                "values (:agent_id, '[\"agent.task_assigned\"]'::jsonb, 2) "
                'on conflict (agent_id) do update set "on" = excluded."on"'
            ),
            {"agent_id": ids["B"]},
        )
        await session.commit()

    holder = {"agent_id": ids["A"]}
    app.dependency_overrides[require_agent] = lambda: SimpleNamespace(
        agent=SimpleNamespace(id=holder["agent_id"]), principal=SimpleNamespace(id=1)
    )
    app.dependency_overrides[require_user] = _user_ctx
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield Env(client, ids, holder)
    finally:
        app.dependency_overrides.pop(require_agent, None)
        app.dependency_overrides.pop(require_user, None)
        agent_ids = list(ids.values())
        async with session_scope() as session:
            await session.execute(
                text("delete from wake_queue where agent_id = any(:ids)"),
                {"ids": agent_ids},
            )
            await session.execute(
                text("delete from event where origin = any(:origins)"),
                {"origins": [f"agent:{agent_id}" for agent_id in agent_ids]},
            )
            await session.execute(
                text("delete from wake_policy where agent_id = any(:ids)"),
                {"ids": agent_ids},
            )
            await session.execute(
                text("delete from audit_log where actor_id = any(:ids) and action like 'task.%'"),
                {"ids": [str(agent_id) for agent_id in agent_ids]},
            )
            await session.execute(
                text(
                    "delete from agent_task where from_agent_id = any(:ids) "
                    "or to_agent_id = any(:ids)"
                ),
                {"ids": agent_ids},
            )
            await session.execute(
                text("delete from agent where id = any(:ids)"), {"ids": agent_ids}
            )
            await session.commit()


def _fact(response) -> dict[str, Any]:
    body = response.json()
    assert response.status_code == 200, body
    assert body["code"] == 0, body
    return body["data"]["fact"]


async def _assign(env: Env, *, sender: str, target: str, title: str, **extra) -> dict:
    env.holder["agent_id"] = env.ids[sender]
    response = await env.client.post(
        "/api/v1/agent/tasks",
        json={"to_agent_id": str(env.ids[target]), "title": title, **extra},
    )
    return _fact(response)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_assign_decline_owner_view_and_audit(env: Env) -> None:
    created = await _assign(env, sender="A", target="B", title="调研银行板块", brief="只要结论")
    task_id = created["task"]["id"]
    assert created["task"]["status"] == "pending"
    assert created["task"]["from_agent_name"].startswith("task-A-")
    assert created["woken_agents"] == [str(env.ids["B"])]  # 定向：只叫醒 B

    # 任务通知的 origin 是 agent:A → held；不会给 B 任何 full / 下单权
    async with session_scope() as session:
        row = (
            await session.execute(
                text("select origin from event where dedupe_key = :key"),
                {"key": f"task-assigned:{task_id}"},
            )
        ).first()
        wakes = (
            await session.execute(
                text("select count(*) from wake_queue where agent_id = :agent and status = 'queued'"),
                {"agent": env.ids["B"]},
            )
        ).scalar_one()
        runs = (
            await session.execute(
                text("select count(*) from run_record where agent_id = :agent"),
                {"agent": env.ids["B"]},
            )
        ).scalar_one()
    assert row is not None
    assert access_for_origin(row[0]) is AccessLevel.HELD
    assert wakes == 1
    assert runs == 0

    env.holder["agent_id"] = env.ids["B"]
    inbox = _fact(await env.client.get("/api/v1/agent/tasks", params={"box": "received"}))
    assert inbox["items"][0]["id"] == task_id
    assert inbox["items"][0]["status"] == "pending"

    declined = _fact(
        await env.client.post(
            f"/api/v1/agent/tasks/{task_id}/decline", json={"reason": "超出 mandate"}
        )
    )
    assert declined["task"]["status"] == "declined"

    env.holder["agent_id"] = env.ids["A"]
    sent = _fact(await env.client.get("/api/v1/agent/tasks", params={"box": "sent"}))
    assert sent["items"][0]["status"] == "declined"
    assert sent["items"][0]["decline_reason"] == "超出 mandate"

    # owner 面板：A 归 OWNER_ID，能看到同一条
    owner = _fact(
        await env.client.get(
            f"/api/v1/my/agents/{env.ids['A']}/tasks", params={"box": "sent"}
        )
    )
    assert owner["items"][0]["id"] == task_id
    assert owner["items"][0]["status"] == "declined"

    async with session_scope() as session:
        actions = dict(
            (
                await session.execute(
                    text(
                        "select action, count(*) from audit_log "
                        "where actor_id = any(:ids) and action like 'task.%' "
                        "group by action"
                    ),
                    {"ids": [str(env.ids["A"]), str(env.ids["B"])]},
                )
            ).all()
        )
    assert actions.get("task.assign") == 1
    assert actions.get("task.decline") == 1


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_depth_three_rejected_over_http(env: Env) -> None:
    first = await _assign(env, sender="A", target="B", title="A->B")
    second = await _assign(
        env, sender="B", target="C", title="B->C", parent_task_id=first["task"]["id"]
    )
    third = await _assign(
        env, sender="C", target="D", title="C->D", parent_task_id=second["task"]["id"]
    )
    assert third["task"]["depth"] == 2

    env.holder["agent_id"] = env.ids["D"]
    response = await env.client.post(
        "/api/v1/agent/tasks",
        json={
            "to_agent_id": str(env.ids["A"]),
            "title": "D->A",
            "parent_task_id": third["task"]["id"],
        },
    )
    assert response.status_code == 422, response.text
    assert response.json()["data"]["code"] == "task.depth_exceeded"
    assert response.json()["data"]["detail"]["depth"] == 3


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_100_task_soak_produces_one_wake(env: Env) -> None:
    """100 条派发 → B 只有 1 条 queued 唤醒（同类 P2 合并），A 一条都没有。"""
    from app.core.config import settings

    old = (
        settings.task_out_per_day,
        settings.task_in_per_day,
        settings.task_pair_per_day,
    )
    settings.task_out_per_day = 200
    settings.task_in_per_day = 200
    settings.task_pair_per_day = 200
    try:
        env.holder["agent_id"] = env.ids["A"]
        for index in range(100):
            response = await env.client.post(
                "/api/v1/agent/tasks",
                json={
                    "to_agent_id": str(env.ids["B"]),
                    "title": f"soak {index}",
                    "brief": "批量派发，验证唤醒不随任务数线性增长",
                },
            )
            assert response.status_code == 200, response.text
    finally:
        (
            settings.task_out_per_day,
            settings.task_in_per_day,
            settings.task_pair_per_day,
        ) = old

    async with session_scope() as session:
        tasks = (
            await session.execute(
                text(
                    "select count(*) from agent_task "
                    "where from_agent_id = :a and to_agent_id = :b"
                ),
                {"a": env.ids["A"], "b": env.ids["B"]},
            )
        ).scalar_one()
        events = (
            await session.execute(
                text(
                    "select count(*) from event where type = 'agent.task_assigned' "
                    "and origin = :origin"
                ),
                {"origin": f"agent:{env.ids['A']}"},
            )
        ).scalar_one()
        wakes_b = (
            await session.execute(
                text("select count(*) from wake_queue where agent_id = :agent"),
                {"agent": env.ids["B"]},
            )
        ).scalar_one()
        wakes_a = (
            await session.execute(
                text("select count(*) from wake_queue where agent_id = :agent"),
                {"agent": env.ids["A"]},
            )
        ).scalar_one()

    assert tasks == 100
    assert events == 100
    assert wakes_b == 1, f"100 条任务应合并成 1 次唤醒，实际 {wakes_b}"
    assert wakes_a == 0
