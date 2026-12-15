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


class OwnerFixture(NamedTuple):
    user_id: uuid.UUID
    principal_id: uuid.UUID


async def _create_owner() -> OwnerFixture:
    """建一个真实的归属用户行。

    apikey 认证按 owner 的 `credential_version` 校验凭据水位（`apikey_identity_block`
    对查无此人的 owner fail-closed 成 `auth.apikey_stale`），所以直接 SQL 造 agent 时
    `owner_user_id` 必须指向真实 `user_account`；`credential_version` 用默认值 0。
    """
    tag = f"{PREFIX}owner-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('user', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        user_id = (
            await session.execute(
                text(
                    "INSERT INTO user_account "
                    "(principal_id, username, password_hash, display_name, status) "
                    "VALUES (:pid, :username, 'x', :tag, 'active') RETURNING id"
                ),
                {"pid": principal_id, "username": tag, "tag": tag},
            )
        ).scalar_one()
        await session.commit()
    return OwnerFixture(user_id=user_id, principal_id=principal_id)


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


async def _drop(agents: list[AgentFixture], owners: list[OwnerFixture]) -> None:
    aids = [agent.agent_id for agent in agents]
    pids = [agent.principal_id for agent in agents] + [
        owner.principal_id for owner in owners
    ]
    uids = [owner.user_id for owner in owners]
    origins = [f"agent:{agent.agent_id}" for agent in agents]
    params = {
        "prefix": f"%{PREFIX}%",
        "trace_prefix": f"{PREFIX}%",
        "aids": aids,
        "pids": pids,
        "uids": uids,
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
        await session.execute(
            text("DELETE FROM user_account WHERE id = ANY(:uids)"), params
        )
        await session.execute(text("DELETE FROM principal WHERE id = ANY(:pids)"), params)
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def two_owners(api_client: AsyncClient) -> AsyncIterator[dict[str, AgentFixture]]:
    owner_a = await _create_owner()
    owner_b = await _create_owner()
    sender = await _create_agent(owner_user_id=owner_a.user_id, subscribe=[])
    victim = await _create_agent(
        owner_user_id=owner_b.user_id,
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
        yield {
            "sender": sender,
            "victim": victim,
            "owner_a": owner_a.user_id,
            "owner_b": owner_b.user_id,
        }
    finally:
        await _drop([sender, victim], [owner_a, owner_b])


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def same_owner_pair(api_client: AsyncClient) -> AsyncIterator[dict[str, AgentFixture]]:
    owner = await _create_owner()
    sender = await _create_agent(owner_user_id=owner.user_id, subscribe=[])
    victim = await _create_agent(
        owner_user_id=owner.user_id,
        subscribe=["agent.task_assigned", "agent.task_status"],
    )
    try:
        yield {"sender": sender, "victim": victim}
    finally:
        await _drop([sender, victim], [owner])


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


INT64_MAX = 2**63 - 1
INT64_MIN = -(2**63)
HUGE_DIGITS = "9" * 5000
SENDER_ROOM = object()

#: `subject_type=room` 的边界矩阵：每一行都必须在发布层 403，且不触发成员查询
#: （越界值走到 `room_member_ids` 会让 asyncpg 抛 `DBAPIError`，超长数字串会让
#: `int()` 抛 `ValueError`，两者冒泡都是 500）。
ROOM_ID_REJECT_CASES = [
    pytest.param(
        str(INT64_MAX + 1), False, None, "room_subject_invalid",
        id="subject-int64-max-plus-one-no-payload",
    ),
    pytest.param(
        HUGE_DIGITS, False, None, "room_subject_invalid",
        id="subject-huge-digits-no-payload",
    ),
    pytest.param(
        str(INT64_MIN), False, None, "room_subject_invalid",
        id="subject-int64-min-no-payload",
    ),
    pytest.param(
        "-1", False, None, "room_subject_invalid", id="subject-negative-no-payload"
    ),
    pytest.param(
        "", False, None, "room_subject_invalid", id="subject-empty-no-payload"
    ),
    pytest.param(
        "0007", False, None, "room_subject_invalid", id="subject-leading-zero"
    ),
    pytest.param(
        "+7", False, None, "room_subject_invalid", id="subject-plus-sign"
    ),
    pytest.param(
        " 7 ", False, None, "room_subject_invalid", id="subject-whitespace"
    ),
    pytest.param(
        SENDER_ROOM, True, INT64_MAX + 1, "room_subject_mismatch",
        id="payload-int64-max-plus-one",
    ),
    pytest.param(
        SENDER_ROOM, True, INT64_MIN - 1, "room_subject_mismatch",
        id="payload-int64-min-minus-one",
    ),
    pytest.param(
        SENDER_ROOM, True, HUGE_DIGITS, "room_subject_mismatch",
        id="payload-huge-digits",
    ),
    pytest.param(
        SENDER_ROOM, True, 1.0, "room_subject_mismatch", id="payload-float"
    ),
    pytest.param(
        SENDER_ROOM, True, "1e3", "room_subject_mismatch",
        id="payload-scientific-string",
    ),
    pytest.param(
        SENDER_ROOM, True, True, "room_subject_mismatch", id="payload-bool"
    ),
    pytest.param(
        SENDER_ROOM, True, None, "room_subject_mismatch", id="payload-null"
    ),
    pytest.param(
        SENDER_ROOM, True, "", "room_subject_mismatch", id="payload-empty-string"
    ),
    pytest.param(
        SENDER_ROOM, True, -1, "room_subject_mismatch", id="payload-negative"
    ),
    pytest.param(
        SENDER_ROOM, True, INT64_MIN, "room_subject_mismatch", id="payload-int64-min"
    ),
    pytest.param(
        SENDER_ROOM, True, INT64_MAX, "room_subject_mismatch",
        id="payload-int64-max-mismatch",
    ),
    pytest.param(
        SENDER_ROOM, True, "0007", "room_subject_mismatch",
        id="payload-leading-zero",
    ),
    pytest.param(
        SENDER_ROOM, True, "+7", "room_subject_mismatch", id="payload-plus-sign"
    ),
    pytest.param(
        str(INT64_MAX + 1), True, SENDER_ROOM, "room_subject_invalid",
        id="subject-over-max-payload-valid",
    ),
    pytest.param(
        str(INT64_MIN), True, SENDER_ROOM, "room_subject_invalid",
        id="subject-int64-min-payload-valid",
    ),
    pytest.param(
        "-1", True, 1, "room_subject_invalid", id="mixed-sign-negative-subject"
    ),
    pytest.param(
        1, True, "-1", "room_subject_mismatch", id="mixed-sign-negative-payload"
    ),
    pytest.param(
        str(INT64_MAX), True, INT64_MAX, None, id="both-int64-max"
    ),
    pytest.param(
        str(INT64_MIN), True, INT64_MIN, "room_subject_invalid",
        id="both-int64-min",
    ),
    pytest.param(
        str(INT64_MAX + 1), True, INT64_MAX + 1, "room_subject_invalid",
        id="both-int64-max-plus-one",
    ),
    pytest.param(
        str(INT64_MIN - 1), True, INT64_MIN - 1, "room_subject_invalid",
        id="both-int64-min-minus-one",
    ),
    pytest.param(
        "0007", True, "0007", "room_subject_invalid",
        id="both-leading-zero-alias",
    ),
]


def _room_variant_body(
    sender: AgentFixture,
    sender_room: int,
    *,
    subject_room: object,
    include_payload_room: bool,
    payload_room: object,
    dedupe_key: str,
) -> dict:
    subject = str(sender_room) if subject_room is SENDER_ROOM else str(subject_room)
    payload: dict[str, object] = {
        "agent_id": str(sender.agent_id),
        "target_agent_id": str(sender.agent_id),
        "reason": "room_id 边界矩阵",
    }
    if include_payload_room:
        payload["room_id"] = (
            sender_room if payload_room is SENDER_ROOM else payload_room
        )
    return {
        "type": "agent.config_requested",
        "subject_type": "room",
        "subject_id": subject,
        "payload": payload,
        "dedupe_key": dedupe_key,
        "trace_id": f"{PREFIX}trace-{uuid.uuid4().hex}",
        "severity": 2,
    }


def _assert_no_stack(response_text: str) -> None:
    for marker in ("Traceback", "DBAPIError", "ValueError", "asyncpg"):
        assert marker not in response_text, f"响应泄漏内部错误：{marker}"


@pytest.mark.parametrize(
    ("subject_room", "include_payload_room", "payload_room", "expected_reason"),
    ROOM_ID_REJECT_CASES,
)
async def test_room_event_invalid_room_id_variants_are_rejected(
    api_client: AsyncClient,
    two_owners: dict[str, AgentFixture],
    subject_room: object,
    include_payload_room: bool,
    payload_room: object,
    expected_reason: str | None,
) -> None:
    """房间 id 的两侧字段都要过 int64 边界与解析保护：非法输入 403，不冒泡 500。"""
    sender = two_owners["sender"]
    sender_room = await _create_room(two_owners["owner_a"], [sender])
    raw_key = f"{PREFIX}{uuid.uuid4().hex}"
    try:
        body = _room_variant_body(
            sender,
            sender_room,
            subject_room=subject_room,
            include_payload_room=include_payload_room,
            payload_room=payload_room,
            dedupe_key=raw_key,
        )
        response = await api_client.post(
            "/api/v1/events", json=body, headers=_headers(sender)
        )
        assert response.status_code == 403, response.text
        data = response.json()["data"]
        assert data["code"] == "event.delivery_forbidden"
        if expected_reason is not None:
            # 必须区分「subject 侧非法」与「payload 侧非法/不一致」：只断言 403 的话，
            # 跳过 subject 校验的变异仍可能因成员查询失败而 403，测试咬不住。
            assert data["detail"]["reason"] == expected_reason
        assert len(response.text) < 1000, "错误响应回显了超长原始输入"
        _assert_no_stack(response.text)
        assert await _event_count(f"agent:{sender.agent_id}:{raw_key}") == 0
    finally:
        await _drop_room(sender_room)


async def test_canonical_room_id_is_visible_to_author(
    api_client: AsyncClient, two_owners: dict[str, AgentFixture]
) -> None:
    """规范 `str(room.id)` 写入后，SQL 按 `subject_id` 原文也能查回（正例对照）。"""
    sender = two_owners["sender"]
    sender_room = await _create_room(two_owners["owner_a"], [sender])
    raw_key = f"{PREFIX}{uuid.uuid4().hex}"
    try:
        body = _room_variant_body(
            sender,
            sender_room,
            subject_room=SENDER_ROOM,
            include_payload_room=True,
            payload_room=SENDER_ROOM,
            dedupe_key=raw_key,
        )
        response = await api_client.post(
            "/api/v1/events", json=body, headers=_headers(sender)
        )
        assert response.status_code == 200, response.text
        keys = await _visible_keys(api_client, sender, "agent.config_requested")
        assert f"agent:{sender.agent_id}:{raw_key}" in keys
    finally:
        await _drop_room(sender_room)


async def test_room_event_mismatch_without_agent_id_does_not_consume_pagination(
    api_client: AsyncClient, two_owners: dict[str, AgentFixture]
) -> None:
    """真正会占分页的攻击形态：不带 `payload.agent_id`，SQL 可见性不会提前排除。

    旧用例的 20 条都带 `payload.agent_id=发送者`，SQL 的 `payload.agent_id is null
    or == viewer` 会在分页前把它们过滤掉，覆盖不到实际攻击。这里连续 30 条用
    「自己房 `payload.room_id` + 受害者房 `subject_id` + 不带 `agent_id`」，受害者
    在 limit=10/20/100 下都必须拿到自己的合法事件。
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

        for _ in range(30):
            raw_key = f"{PREFIX}{uuid.uuid4().hex}"
            body = _body(type_="agent.config_requested", target=sender, dedupe_key=raw_key)
            body["subject_type"] = "room"
            body["subject_id"] = str(victim_room)
            # 关键：不带 agent_id。否则 SQL 可见性会先按 agent_id 把这些行排掉，
            # 分页挤占的回归就测不到。
            body["payload"] = {
                "target_agent_id": str(sender.agent_id),
                "room_id": sender_room,
                "reason": "无 agent_id 的房间分页挤占",
            }
            response = await api_client.post(
                "/api/v1/events", json=body, headers=_headers(sender)
            )
            assert response.status_code == 403, response.text
            assert response.json()["data"]["code"] == "event.delivery_forbidden"
            _assert_no_stack(response.text)
            assert await _event_count(f"agent:{sender.agent_id}:{raw_key}") == 0

        expected = f"agent:{victim.agent_id}:{legit_key}"
        for limit in (10, 20, 100):
            response = await api_client.get(
                "/api/v1/events",
                params={"types": "agent.config_requested", "limit": limit},
                headers=_headers(victim),
            )
            assert response.status_code == 200, response.text
            keys = [item["dedupe_key"] for item in response.json()["data"]["events"]]
            assert expected in keys, f"limit={limit} 时受害者事件被挤掉"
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
