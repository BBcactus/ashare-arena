"""事件投递授权与读侧跨租户注入（P1/P2）。

漏洞一（唤醒侧）：任一 agent 用自己的 apikey 调通用 `POST /api/v1/events`，把
`agent.self_trigger` 的 `payload.agent_id` 指向**别人的 agent**，就能把内容写进
对方上下文并把它唤醒。

漏洞二（读侧）：`subject_type` 写成 `stock` 等公共主体、payload 不带 `agent_id`
时，事件不满足任何可见性过滤，会出现在**所有租户** agent 的 `GET /events` 里。
agent 来源的事件必须有可见性锚点：`payload.agent_id`（读侧按它隐藏给其他 agent）
或 `subject_type=room`（读侧按房间成员判定，发布层校验发布者与目标都在房内）。

P2：`agent.task_assigned` 必须由任务 API 产生（先落 `agent_task` 行），通用
`/events` 直接伪造会被生产者白名单拒掉。

真库 + 真 app：apikey 认证、wake_policy 匹配、wake_queue 入队、读侧可见性都要读回
真行，内存 Fake 证明不了。临时数据自建自清。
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


async def _visible_keys(
    api_client: AsyncClient, viewer: AgentFixture, event_type: str
) -> list[str]:
    response = await api_client.get(
        "/api/v1/events",
        params={"types": event_type, "limit": 200},
        headers=_headers(viewer),
    )
    assert response.status_code == 200, response.text
    return [item["dedupe_key"] for item in response.json()["data"]["events"]]


async def _create_room(owner_user_id: uuid.UUID, members: list[AgentFixture]) -> int:
    async with session_scope() as session:
        room_id = (
            await session.execute(
                text(
                    "INSERT INTO chat_room (owner_user_id, name) "
                    "VALUES (:owner, :name) RETURNING id"
                ),
                {"owner": owner_user_id, "name": f"{PREFIX}room-{uuid.uuid4().hex[:8]}"},
            )
        ).scalar_one()
        for member in members:
            await session.execute(
                text(
                    "INSERT INTO chat_room_member (room_id, agent_id) "
                    "VALUES (:room, :agent)"
                ),
                {"room": room_id, "agent": member.agent_id},
            )
        await session.commit()
    return int(room_id)


async def _drop_room(room_id: int) -> None:
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM chat_room_message WHERE room_id = :room"), {"room": room_id}
        )
        await session.execute(
            text("DELETE FROM chat_room_member WHERE room_id = :room"), {"room": room_id}
        )
        await session.execute(text("DELETE FROM chat_room WHERE id = :room"), {"room": room_id})
        await session.commit()


async def _task_count(sender: AgentFixture, victim: AgentFixture) -> int:
    async with session_scope() as session:
        return int(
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


async def test_task_assigned_via_generic_events_is_rejected(
    api_client: AsyncClient, two_owners: dict[str, AgentFixture]
) -> None:
    """`agent.task_assigned` 只能由任务 API 产生；通用 `/events` 伪造一律 403。

    跨 owner 只是其中一个变体——同 owner 直接发事件同样绕过任务状态机（无 task 行、
    无 depth/配额/审计），也必须在生产者白名单层拒掉。
    """
    sender = two_owners["sender"]
    victim = two_owners["victim"]
    raw_key = f"{PREFIX}{uuid.uuid4().hex}"
    body = _body(type_="agent.task_assigned", target=victim, dedupe_key=raw_key)
    scoped_key = f"agent:{sender.agent_id}:{raw_key}"

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_headers(sender)
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "event.type_forbidden"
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


async def test_self_trigger_to_same_owner_other_agent_is_rejected(
    api_client: AsyncClient, same_owner_pair: dict[str, AgentFixture]
) -> None:
    """同 owner 的其他 agent 也不是 self_trigger 的合法目标：只能指向自己。"""
    sender = same_owner_pair["sender"]
    victim = same_owner_pair["victim"]
    raw_key = f"{PREFIX}{uuid.uuid4().hex}"
    scoped_key = f"agent:{sender.agent_id}:{raw_key}"

    response = await api_client.post(
        "/api/v1/events",
        json=_body(type_="agent.self_trigger", target=victim, dedupe_key=raw_key),
        headers=_headers(sender),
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


async def test_same_owner_cannot_forge_task_assigned_via_events(
    api_client: AsyncClient, same_owner_pair: dict[str, AgentFixture]
) -> None:
    """同 owner 也不能用 `/events` 伪造任务派发：必须走任务 API 才有 `agent_task` 行。"""
    sender = same_owner_pair["sender"]
    victim = same_owner_pair["victim"]
    raw_key = f"{PREFIX}{uuid.uuid4().hex}"
    scoped_key = f"agent:{sender.agent_id}:{raw_key}"

    response = await api_client.post(
        "/api/v1/events",
        json=_body(type_="agent.task_assigned", target=victim, dedupe_key=raw_key),
        headers=_headers(sender),
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "event.type_forbidden"
    assert await _event_count(scoped_key) == 0
    assert await _wake_count(victim, scoped_key) == 0
    assert await _task_count(sender, victim) == 0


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
    body = _body(type_="agent.reply", target=victim, dedupe_key=raw_key)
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
# 读侧跨租户注入（P1）：公共 subject 不能因为缺少可见性锚点就变成所有租户可见
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("subject_type", "subject_id"),
    [("stock", "600000"), ("user", str(uuid.uuid4())), ("order", "1")],
)
async def test_public_subject_event_is_hidden_from_other_tenant(
    api_client: AsyncClient,
    two_owners: dict[str, AgentFixture],
    subject_type: str,
    subject_id: str,
) -> None:
    """非 agent/room 的 subject + `payload.agent_id=自己`：自己读得到，别的租户读不到。"""
    sender = two_owners["sender"]
    victim = two_owners["victim"]
    raw_key = f"{PREFIX}{uuid.uuid4().hex}"
    scoped_key = f"agent:{sender.agent_id}:{raw_key}"
    body = _body(type_="agent.config_requested", target=sender, dedupe_key=raw_key)
    body["subject_type"] = subject_type
    body["subject_id"] = subject_id
    body["payload"] = {
        "agent_id": str(sender.agent_id),
        "target_agent_id": str(sender.agent_id),
        "reason": "公共 subject 读侧注入测试",
    }

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_headers(sender)
    )

    assert response.status_code == 200, response.text
    assert await _event_count(scoped_key) == 1
    assert scoped_key in await _visible_keys(api_client, sender, "agent.config_requested")
    assert scoped_key not in await _visible_keys(
        api_client, victim, "agent.config_requested"
    )


@pytest.mark.parametrize(
    ("subject_type", "subject_id"),
    [("stock", "600000"), ("user", str(uuid.uuid4())), ("order", "1")],
)
async def test_public_subject_without_agent_id_is_rejected(
    api_client: AsyncClient,
    two_owners: dict[str, AgentFixture],
    subject_type: str,
    subject_id: str,
) -> None:
    """公共 subject 且 payload 不带 `agent_id`：没有可见性锚点，必须拒。"""
    sender = two_owners["sender"]
    raw_key = f"{PREFIX}{uuid.uuid4().hex}"
    scoped_key = f"agent:{sender.agent_id}:{raw_key}"
    body = _body(type_="agent.config_requested", target=sender, dedupe_key=raw_key)
    body["subject_type"] = subject_type
    body["subject_id"] = subject_id
    body["payload"] = {
        "target_agent_id": str(sender.agent_id),
        "reason": "无 agent_id 的公共 subject",
    }

    response = await api_client.post(
        "/api/v1/events", json=body, headers=_headers(sender)
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "event.delivery_forbidden"
    assert await _event_count(scoped_key) == 0


async def test_agent_cannot_inject_into_other_tenants_room(
    api_client: AsyncClient, two_owners: dict[str, AgentFixture]
) -> None:
    """`subject_type=room` 指向别人的房间：发布者不是成员，读侧成员也不能收到。"""
    sender = two_owners["sender"]
    victim = two_owners["victim"]
    room_id = await _create_room(two_owners["owner_b"], [victim])
    raw_key = f"{PREFIX}{uuid.uuid4().hex}"
    scoped_key = f"agent:{sender.agent_id}:{raw_key}"
    body = _body(type_="agent.config_requested", target=sender, dedupe_key=raw_key)
    body["subject_type"] = "room"
    body["subject_id"] = str(room_id)
    body["payload"] = {
        "agent_id": str(sender.agent_id),
        "target_agent_id": str(sender.agent_id),
        "reason": "跨租户房间注入测试",
    }
    try:
        response = await api_client.post(
            "/api/v1/events", json=body, headers=_headers(sender)
        )
        assert response.status_code == 403, response.text
        assert response.json()["data"]["code"] == "event.delivery_forbidden"
        assert await _event_count(scoped_key) == 0
        assert scoped_key not in await _visible_keys(
            api_client, victim, "agent.config_requested"
        )
    finally:
        await _drop_room(room_id)


async def test_room_event_payload_room_must_match_subject(
    api_client: AsyncClient, two_owners: dict[str, AgentFixture]
) -> None:
    """`payload.room_id` 与 `subject_id` 不一致必须 403，且不占受害者分页。

    漏洞：授权与 Python 可见性看 `payload.room_id`（发送者房间），`GET /events` 的
    SQL 分页却看 `subject_id`（受害者房间）。发送者用自己房间通过授权、把 subject
    写成受害者房间，内容最终被 Python 隐藏，但 20 条就能把受害者 `limit=20` 挤成 0。
    """
    sender = two_owners["sender"]
    victim = two_owners["victim"]
    sender_room = await _create_room(two_owners["owner_a"], [sender])
    victim_room = await _create_room(two_owners["owner_b"], [victim])
    legit_key = f"{PREFIX}{uuid.uuid4().hex}"
    try:
        legit = await api_client.post(
            "/api/v1/events",
            json=_body(type_="agent.config_requested", target=victim, dedupe_key=legit_key),
            headers=_headers(victim),
        )
        assert legit.status_code == 200, legit.text

        for _ in range(20):
            raw_key = f"{PREFIX}{uuid.uuid4().hex}"
            body = _body(type_="agent.config_requested", target=sender, dedupe_key=raw_key)
            body["subject_type"] = "room"
            body["subject_id"] = str(victim_room)
            body["payload"] = {
                "agent_id": str(sender.agent_id),
                "target_agent_id": str(sender.agent_id),
                "room_id": sender_room,
                "reason": "room_id 与 subject 不一致",
            }
            response = await api_client.post(
                "/api/v1/events", json=body, headers=_headers(sender)
            )
            assert response.status_code == 403, response.text
            assert response.json()["data"]["code"] == "event.delivery_forbidden"
            assert await _event_count(f"agent:{sender.agent_id}:{raw_key}") == 0

        response = await api_client.get(
            "/api/v1/events",
            params={"types": "agent.config_requested", "limit": 20},
            headers=_headers(victim),
        )
        assert response.status_code == 200, response.text
        keys = [item["dedupe_key"] for item in response.json()["data"]["events"]]
        assert f"agent:{victim.agent_id}:{legit_key}" in keys, (
            "不一致事件挤掉了受害者分页"
        )
    finally:
        await _drop_room(sender_room)
        await _drop_room(victim_room)


# ---------------------------------------------------------------------------
# 合法链路（绿测试）：修复不能误伤这些真实路径
# ---------------------------------------------------------------------------


async def test_same_owner_agent_can_assign_task_via_task_api(
    api_client: AsyncClient, same_owner_pair: dict[str, AgentFixture]
) -> None:
    """同一个 owner 名下的 agent 经任务 API 互派任务照常工作。"""
    sender = same_owner_pair["sender"]
    victim = same_owner_pair["victim"]

    response = await api_client.post(
        "/api/v1/agent/tasks",
        json={"to_agent_id": str(victim.agent_id), "title": "同 owner 派单"},
        headers=_headers(sender),
    )

    assert response.status_code == 200, response.text
    fact = response.json()["data"]["fact"]
    task_id = fact["task"]["id"]
    assert str(victim.agent_id) in fact["woken_agents"]
    assert await _task_count(sender, victim) == 1
    assert await _wake_count(victim, f"task-assigned:{task_id}") == 1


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
