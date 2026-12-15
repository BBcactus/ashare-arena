"""事件投递授权（P1：跨租户投递 `agent.task_assigned` / `agent.self_trigger`）。

漏洞：任一 agent 用自己的 apikey 调通用 `POST /api/v1/events`，把
`agent.task_assigned` / `agent.self_trigger` 的 `payload.agent_id` 指向**别人的 agent**，
就能把内容写进对方上下文并把它唤醒（跨租户写入 + 提示注入面）。

本文件先落三条红用例（修复前应当失败）：

1. 跨 owner 的 `agent.task_assigned` 必须被拒，且不产生唤醒；
2. 对非自己 agent 的 `agent.self_trigger` 必须被拒；
3. 被拒的投递不能在 `wake_queue` 留残留行（不能先入队再清理）。

真库 + 真 app：apikey 认证、wake_policy 匹配、wake_queue 入队都要读回真行，
内存 Fake 证明不了这三件事。临时数据自建自清。
"""
from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

PREFIX = "delivauth-"
OWNER_KEY = "delivauth-owner-key"
SERVICE_TOKEN = "delivauth-service-token"


class AgentFixture(NamedTuple):
    agent_id: uuid.UUID
    principal_id: uuid.UUID
    owner_user_id: uuid.UUID
    apikey: str
    name: str


async def _create_agent(*, owner_user_id: uuid.UUID, subscribe: list[str]) -> AgentFixture:
    from app.identity.application.agents import IssueApiKey
    from app.identity.infrastructure.sql_repository import SqlIdentityRepository

    tag = f"{PREFIX}{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent "
                    "(principal_id, name, role, memory_namespace, status, owner_user_id) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, 'active', :owner) "
                    "RETURNING id"
                ),
                {"pid": principal_id, "name": tag, "ns": f"agent.{tag}", "owner": owner_user_id},
            )
        ).scalar_one()
        await session.execute(
            text(
                'INSERT INTO wake_policy (agent_id, "on", priority) '
                "VALUES (:agent_id, CAST(:on AS jsonb), 2) "
                'ON CONFLICT (agent_id) DO UPDATE SET "on" = EXCLUDED."on"'
            ),
            {"agent_id": agent_id, "on": json.dumps(subscribe)},
        )
        apikey, _key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name=tag, ttl_days=1
        )
        await session.commit()
    return AgentFixture(
        agent_id=agent_id,
        principal_id=principal_id,
        owner_user_id=owner_user_id,
        apikey=apikey,
        name=tag,
    )


async def _drop(agents: list[AgentFixture]) -> None:
    aids = [agent.agent_id for agent in agents]
    pids = [agent.principal_id for agent in agents]
    origins = [f"agent:{agent.agent_id}" for agent in agents]
    params = {
        "prefix": f"%{PREFIX}%",
        "trace_prefix": f"{PREFIX}%",
        "aids": aids,
        "pids": pids,
        "actor_ids": [str(agent.agent_id) for agent in agents],
        "origins": origins,
    }
    async with session_scope() as session:
        event_ids = (
            "SELECT id FROM event WHERE dedupe_key LIKE :prefix OR origin = ANY(:origins)"
        )
        await session.execute(
            text(f"DELETE FROM event_delivery WHERE event_id IN ({event_ids})"), params
        )
        await session.execute(
            text(f"DELETE FROM subscription_skip WHERE event_id IN ({event_ids})"), params
        )
        await session.execute(
            text(f"DELETE FROM wake_queue WHERE event_id IN ({event_ids})"), params
        )
        await session.execute(
            text(
                "DELETE FROM event "
                "WHERE dedupe_key LIKE :prefix OR origin = ANY(:origins)"
            ),
            params,
        )
        await session.execute(
            text(
                "DELETE FROM audit_log "
                "WHERE trace_id LIKE :trace_prefix OR actor_id = ANY(:actor_ids)"
            ),
            params,
        )
        await session.execute(
            text("DELETE FROM apikey WHERE principal_id = ANY(:pids)"), params
        )
        await session.execute(
            text(
                "DELETE FROM agent_task "
                "WHERE from_agent_id = ANY(:aids) OR to_agent_id = ANY(:aids)"
            ),
            params,
        )
        await session.execute(text("DELETE FROM wake_policy WHERE agent_id = ANY(:aids)"), params)
        await session.execute(text("DELETE FROM agent WHERE id = ANY(:aids)"), params)
        await session.execute(text("DELETE FROM principal WHERE id = ANY(:pids)"), params)
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def two_owners(api_client: AsyncClient) -> AsyncIterator[dict[str, AgentFixture]]:
    owner_a = uuid.uuid4()
    owner_b = uuid.uuid4()
    sender = await _create_agent(owner_user_id=owner_a, subscribe=[])
    victim = await _create_agent(
        owner_user_id=owner_b,
        subscribe=[
            "agent.task_assigned",
            "agent.self_trigger",
            "human.directive",
            "market.*",
            "risk.*",
            "contest.*",
            "room.mention",
        ],
    )
    try:
        yield {"sender": sender, "victim": victim, "owner_a": owner_a, "owner_b": owner_b}
    finally:
        await _drop([sender, victim])


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def same_owner_pair(api_client: AsyncClient) -> AsyncIterator[dict[str, AgentFixture]]:
    owner = uuid.uuid4()
    sender = await _create_agent(owner_user_id=owner, subscribe=[])
    victim = await _create_agent(
        owner_user_id=owner,
        subscribe=["agent.task_assigned", "agent.task_status"],
    )
    try:
        yield {"sender": sender, "victim": victim}
    finally:
        await _drop([sender, victim])


def _headers(agent: AgentFixture) -> dict[str, str]:
    return {"Authorization": f"Bearer {agent.apikey}"}


def _body(
    *,
    type_: str,
    target: AgentFixture,
    dedupe_key: str,
) -> dict:
    trace_id = f"{PREFIX}trace-{uuid.uuid4().hex}"
    payload = {
        "agent_id": str(target.agent_id),
        "target_agent_id": str(target.agent_id),
        "reason": "跨租户投递测试",
    }
    if type_ == "agent.task_assigned":
        payload.update({"task_id": 999999, "from_agent_id": "forged", "title": "forged task"})
    return {
        "type": type_,
        "subject_type": "agent",
        "subject_id": str(target.agent_id),
        "payload": payload,
        "dedupe_key": dedupe_key,
        "trace_id": trace_id,
        "severity": 2,
    }


async def _event_count(dedupe_key: str) -> int:
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    text("SELECT count(*) FROM event WHERE dedupe_key = :key"),
                    {"key": dedupe_key},
                )
            ).scalar_one()
        )


async def _wake_count(agent: AgentFixture, dedupe_key: str) -> int:
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    text(
                        "SELECT count(*) FROM wake_queue q "
                        "JOIN event e ON e.id = q.event_id "
                        "WHERE q.agent_id = :agent AND e.dedupe_key = :key"
                    ),
                    {"agent": agent.agent_id, "key": dedupe_key},
                )
            ).scalar_one()
        )


async def test_cross_owner_task_assigned_is_rejected(
    api_client: AsyncClient, two_owners: dict[str, AgentFixture]
) -> None:
    """A 用自己的 apikey 给 owner 不同的 B 派任务：必须 403，不能落事件/入队。"""
    sender = two_owners["sender"]
    victim = two_owners["victim"]
    raw_key = f"{PREFIX}{uuid.uuid4().hex}"
    body = _body(type_="agent.task_assigned", target=victim, dedupe_key=raw_key)
    scoped_key = f"agent:{sender.agent_id}:{raw_key}"

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_headers(sender)
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "event.delivery_forbidden"
    assert await _event_count(scoped_key) == 0
    assert await _wake_count(victim, scoped_key) == 0


async def test_self_trigger_to_other_agent_is_rejected(
    api_client: AsyncClient, two_owners: dict[str, AgentFixture]
) -> None:
    """`agent.self_trigger` 只能指向自己；指向他人（哪怕同 owner）一律拒。"""
    sender = two_owners["sender"]
    victim = two_owners["victim"]
    raw_key = f"{PREFIX}{uuid.uuid4().hex}"
    body = _body(type_="agent.self_trigger", target=victim, dedupe_key=raw_key)
    scoped_key = f"agent:{sender.agent_id}:{raw_key}"

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_headers(sender)
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "event.delivery_forbidden"
    assert await _event_count(scoped_key) == 0
    assert await _wake_count(victim, scoped_key) == 0


async def test_cross_owner_task_route_rejects_without_task_row(
    api_client: AsyncClient, two_owners: dict[str, AgentFixture]
) -> None:
    """任务路由（MCP `task_assign` 同一条）也必须收口：403 且不落 `agent_task` 行。

    发布层拒绝会抛异常，路由的 `session_scope` 回滚：任务行、事件、队列都不能留下。
    """
    sender = two_owners["sender"]
    victim = two_owners["victim"]

    response = await api_client.post(
        "/api/v1/agent/tasks",
        json={"to_agent_id": str(victim.agent_id), "title": "跨 owner 派单"},
        headers=_headers(sender),
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "event.delivery_forbidden"
    async with session_scope() as session:
        task_rows = int(
            (
                await session.execute(
                    text(
                        "SELECT count(*) FROM agent_task "
                        "WHERE from_agent_id = :sender AND to_agent_id = :victim"
                    ),
                    {"sender": sender.agent_id, "victim": victim.agent_id},
                )
            ).scalar_one()
        )
    assert task_rows == 0


async def test_subject_only_cross_owner_write_is_rejected(
    api_client: AsyncClient, two_owners: dict[str, AgentFixture]
) -> None:
    """payload 只写自己、subject 写别人的 agent：投递会收敛到自己，但受害者读得到。

    读侧可见性（`subject_type='agent'`）让这条事件出现在受害者的上下文里，所以它也是
    跨租户写入，必须在发布前拒掉（不能只看 wake 目标）。
    """
    sender = two_owners["sender"]
    victim = two_owners["victim"]
    raw_key = f"{PREFIX}{uuid.uuid4().hex}"
    body = _body(type_="agent.task_assigned", target=victim, dedupe_key=raw_key)
    body["payload"] = {"agent_id": str(sender.agent_id), "reason": "subject 注入"}
    scoped_key = f"agent:{sender.agent_id}:{raw_key}"

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_headers(sender)
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "event.delivery_forbidden"
    assert await _event_count(scoped_key) == 0


async def test_rejected_delivery_leaves_no_wake_queue_rows(
    api_client: AsyncClient, two_owners: dict[str, AgentFixture]
) -> None:
    """拒绝发生在落库/入队之前：两次伪造投递后 B 的队列里不能有任何残留。"""
    sender = two_owners["sender"]
    victim = two_owners["victim"]
    keys = [f"{PREFIX}{uuid.uuid4().hex}" for _ in range(2)]
    bodies = [
        _body(type_="agent.task_assigned", target=victim, dedupe_key=keys[0]),
        _body(type_="agent.self_trigger", target=victim, dedupe_key=keys[1]),
    ]

    for body in bodies:
        response = await api_client.post(
            "/api/v1/events", json=body, headers=_headers(sender)
        )
        assert response.status_code == 403, response.text

    async with session_scope() as session:
        rows = int(
            (
                await session.execute(
                    text(
                        "SELECT count(*) FROM wake_queue q "
                        "JOIN event e ON e.id = q.event_id "
                        "WHERE q.agent_id = :agent AND e.dedupe_key LIKE :prefix"
                    ),
                    {"agent": victim.agent_id, "prefix": f"agent:{sender.agent_id}:{PREFIX}%"},
                )
            ).scalar_one()
        )
    assert rows == 0

# ---------------------------------------------------------------------------
# 合法链路（绿测试）：修复不能误伤这些真实路径
# ---------------------------------------------------------------------------


async def test_same_owner_agent_can_assign_task(
    api_client: AsyncClient, same_owner_pair: dict[str, AgentFixture]
) -> None:
    """同一个 owner 名下的 agent 互派任务照常工作（同 owner = 合法投递范围）。"""
    sender = same_owner_pair["sender"]
    victim = same_owner_pair["victim"]
    raw_key = f"{PREFIX}{uuid.uuid4().hex}"
    scoped_key = f"agent:{sender.agent_id}:{raw_key}"

    response = await api_client.post(
        "/api/v1/events",
        json=_body(type_="agent.task_assigned", target=victim, dedupe_key=raw_key),
        headers=_headers(sender),
    )

    assert response.status_code == 200, response.text
    assert str(victim.agent_id) in response.json()["data"]["woken_agents"]
    assert await _wake_count(victim, scoped_key) == 1


async def test_owner_key_can_direct_own_agent(
    api_client: AsyncClient,
    two_owners: dict[str, AgentFixture],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """owner key 是受信人工通道：给任意 agent 发 `human.directive` 照常投递。"""
    victim = two_owners["victim"]
    monkeypatch.setattr(settings, "zt_owner_key", OWNER_KEY)
    raw_key = f"{PREFIX}{uuid.uuid4().hex}"

    response = await api_client.post(
        "/api/v1/events",
        json=_body(type_="human.directive", target=victim, dedupe_key=raw_key),
        headers={"X-ZT-Key": OWNER_KEY},
    )

    assert response.status_code == 200, response.text
    assert str(victim.agent_id) in response.json()["data"]["woken_agents"]
    assert await _wake_count(victim, raw_key) == 1


async def test_service_token_can_wake_agent_for_internal_event(
    api_client: AsyncClient,
    two_owners: dict[str, AgentFixture],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """服务间 token 是受信内部链：行情/风控类事件照常定向唤醒 agent。"""
    victim = two_owners["victim"]
    monkeypatch.setattr(settings, "arena_service_token", SERVICE_TOKEN)
    raw_key = f"{PREFIX}{uuid.uuid4().hex}"
    body = _body(type_="market.limit_up", target=victim, dedupe_key=raw_key)
    body.update({"subject_type": "stock", "subject_id": "600000", "origin": "rule"})

    response = await api_client.post(
        "/api/v1/events",
        json=body,
        headers={"X-Arena-Service-Token": SERVICE_TOKEN},
    )

    assert response.status_code == 200, response.text
    assert str(victim.agent_id) in response.json()["data"]["woken_agents"]
    assert await _wake_count(victim, f"service:{raw_key}") == 1


async def test_room_members_can_mention_each_other(
    api_client: AsyncClient, two_owners: dict[str, AgentFixture]
) -> None:
    """同一房间的成员互相 @ 是合法社交链路（跨 owner 也按房间成员放行）。"""
    sender = two_owners["sender"]
    victim = two_owners["victim"]
    async with session_scope() as session:
        room_id = (
            await session.execute(
                text(
                    "INSERT INTO chat_room (owner_user_id, name) "
                    "VALUES (:owner, :name) RETURNING id"
                ),
                {"owner": two_owners["owner_a"], "name": f"{PREFIX}room"},
            )
        ).scalar_one()
        await session.execute(
            text(
                "INSERT INTO chat_room_member (room_id, agent_id) "
                "VALUES (:room, :a), (:room, :b)"
            ),
            {"room": room_id, "a": sender.agent_id, "b": victim.agent_id},
        )
        await session.commit()
    try:
        response = await api_client.post(
            "/api/v1/events/self-trigger",
            json={
                "room_id": room_id,
                "content": f"@{victim.name} 看一下银行板块的量",
                "reason": "房间内委托",
                "subject_type": "room",
                "subject_id": str(room_id),
            },
            headers=_headers(sender),
        )
        assert response.status_code == 200, response.text
        async with session_scope() as session:
            wakes = int(
                (
                    await session.execute(
                        text(
                            "SELECT count(*) FROM wake_queue q "
                            "JOIN event e ON e.id = q.event_id "
                            "WHERE q.agent_id = :agent AND e.type = 'room.mention' "
                            "AND e.origin = :origin"
                        ),
                        {"agent": victim.agent_id, "origin": f"agent:{sender.agent_id}"},
                    )
                ).scalar_one()
            )
        assert wakes == 1
    finally:
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM chat_room_message WHERE room_id = :room"), {"room": room_id}
            )
            await session.execute(
                text("DELETE FROM chat_room_member WHERE room_id = :room"), {"room": room_id}
            )
            await session.execute(text("DELETE FROM chat_room WHERE id = :room"), {"room": room_id})
            await session.commit()


@pytest.mark.parametrize(
    ("event_type", "origin", "subscribe_hint"),
    [
        ("risk.stop_loss", "rule", "风控内部事件"),
        ("contest.rank_moved", "scheduler", "比赛内部事件"),
    ],
)
async def test_internal_rule_and_scheduler_events_still_wake_agents(
    two_owners: dict[str, AgentFixture],
    event_type: str,
    origin: str,
    subscribe_hint: str,
) -> None:
    """进程内 rule/scheduler 是受信来源：风控与赛事事件照常定向唤醒。"""
    victim = two_owners["victim"]
    raw_key = f"{PREFIX}{uuid.uuid4().hex}"
    async with session_scope() as session:
        receipt = await PublishEvent(SqlEventStore(session)).execute(
            NewEvent(
                type=event_type,
                subject_type="agent",
                subject_id=str(victim.agent_id),
                payload={
                    "agent_id": str(victim.agent_id),
                    "target_agent_id": str(victim.agent_id),
                },
                dedupe_key=raw_key,
                origin=origin,
                severity=1,
            )
        )
        await session.commit()
    assert str(victim.agent_id) in [str(item) for item in receipt.woken_agents], subscribe_hint
    assert await _wake_count(victim, raw_key) == 1
