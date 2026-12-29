"""`GET /api/v1/events/{id}` 的读侧可见性（item 92，审计 P1-3）。

列表接口 `GET /events` 已经按 `visible_to_agent` 过滤（subject 是别的 agent /
payload 点名别人 → 不返回），但单条详情直接 `get_event(id)` 返回任何事件，还带出
同一 `trace_id` 的整条链路——agent B 拿 A 的事件 id 就能读到 A 的事件详情与上下文
（IDOR）。修法与列表同口径：不可见返回 404（不泄露存在性），链路同样过滤。

真库 + 真 app：可见性要在 SQL 行上判定，内存 Fake 证明不了。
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

from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

PREFIX = "item92d-"


class AgentFixture(NamedTuple):
    agent_id: uuid.UUID
    principal_id: uuid.UUID
    apikey: str


async def _create_agent() -> AgentFixture:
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
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, status) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, 'active') RETURNING id"
                ),
                {"pid": principal_id, "name": tag, "ns": f"agent.{tag}"},
            )
        ).scalar_one()
        apikey, _key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name=tag, ttl_days=1
        )
        await session.commit()
    return AgentFixture(agent_id=agent_id, principal_id=principal_id, apikey=apikey)


async def _insert_event(
    *,
    event_type: str,
    subject_type: str,
    subject_id: str,
    payload: dict,
    dedupe_key: str,
    origin: str,
    trace_id: str,
    severity: int = 1,
) -> int:
    async with session_scope() as session:
        event_id = (
            await session.execute(
                text(
                    "INSERT INTO event (type, severity, subject_type, subject_id, payload, "
                    "dedupe_key, origin, trace_id, as_of) "
                    "VALUES (:type, :severity, :stype, :sid, CAST(:payload AS jsonb), "
                    ":key, :origin, :trace, now()) RETURNING id"
                ),
                {
                    "type": event_type,
                    "severity": severity,
                    "stype": subject_type,
                    "sid": subject_id,
                    "payload": json.dumps(payload),
                    "key": dedupe_key,
                    "origin": origin,
                    "trace": trace_id,
                },
            )
        ).scalar_one()
        await session.commit()
    return int(event_id)


async def _drop(agents: list[AgentFixture]) -> None:
    params = {
        "prefix": f"%{PREFIX}%",
        "aids": [agent.agent_id for agent in agents],
        "pids": [agent.principal_id for agent in agents],
    }
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM event WHERE dedupe_key LIKE :prefix"), params
        )
        for agent in agents:
            await session.execute(
                text("DELETE FROM apikey WHERE principal_id = :pid"),
                {"pid": agent.principal_id},
            )
            await session.execute(
                text("DELETE FROM agent WHERE id = :aid"), {"aid": agent.agent_id}
            )
            await session.execute(
                text("DELETE FROM principal WHERE id = :pid"),
                {"pid": agent.principal_id},
            )
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def agent(api_client: AsyncClient) -> AsyncIterator[AgentFixture]:
    created = await _create_agent()
    try:
        yield created
    finally:
        await _drop([created])


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def other_agent(api_client: AsyncClient) -> AsyncIterator[AgentFixture]:
    created = await _create_agent()
    try:
        yield created
    finally:
        await _drop([created])


def _headers(agent: AgentFixture) -> dict[str, str]:
    return {"Authorization": f"Bearer {agent.apikey}"}


async def _detail(client: AsyncClient, agent: AgentFixture, event_id: int):
    return await client.get(f"/api/v1/events/{event_id}", headers=_headers(agent))


async def test_agent_cannot_read_another_agents_event(
    api_client: AsyncClient, agent: AgentFixture, other_agent: AgentFixture
) -> None:
    event_id = await _insert_event(
        event_type="agent.status_changed",
        subject_type="agent",
        subject_id=str(other_agent.agent_id),
        payload={"agent_id": str(other_agent.agent_id)},
        dedupe_key=f"{PREFIX}{uuid.uuid4().hex}",
        origin="human",
        trace_id=f"{PREFIX}trace-{uuid.uuid4().hex}",
    )

    response = await _detail(api_client, agent, event_id)

    assert response.status_code == 404, response.text
    assert response.json()["data"]["code"] == "not_found"


async def test_agent_cannot_read_event_naming_another_agent_in_payload(
    api_client: AsyncClient, agent: AgentFixture, other_agent: AgentFixture
) -> None:
    """subject 不是 agent，但 payload.agent_id 点名别人 → 同样不可见（列表同口径）。"""
    event_id = await _insert_event(
        event_type="agent.config_changed",
        subject_type="config",
        subject_id=str(other_agent.agent_id),
        payload={"agent_id": str(other_agent.agent_id)},
        dedupe_key=f"{PREFIX}{uuid.uuid4().hex}",
        origin="human",
        trace_id=f"{PREFIX}trace-{uuid.uuid4().hex}",
    )

    response = await _detail(api_client, agent, event_id)

    assert response.status_code == 404, response.text


async def test_agent_can_read_own_and_public_events(
    api_client: AsyncClient, agent: AgentFixture
) -> None:
    own_id = await _insert_event(
        event_type="agent.status_changed",
        subject_type="agent",
        subject_id=str(agent.agent_id),
        payload={"agent_id": str(agent.agent_id)},
        dedupe_key=f"{PREFIX}{uuid.uuid4().hex}",
        origin="human",
        trace_id=f"{PREFIX}trace-{uuid.uuid4().hex}",
    )
    public_id = await _insert_event(
        event_type="market.limit_up",
        subject_type="stock",
        subject_id="600000",
        payload={"code": "600000"},
        dedupe_key=f"{PREFIX}{uuid.uuid4().hex}",
        origin="rule",
        trace_id=f"{PREFIX}trace-{uuid.uuid4().hex}",
    )

    own = await _detail(api_client, agent, own_id)
    public = await _detail(api_client, agent, public_id)

    assert own.status_code == 200, own.text
    assert own.json()["data"]["event"]["id"] == own_id
    assert public.status_code == 200, public.text


async def test_trace_chain_is_filtered_too(
    api_client: AsyncClient, agent: AgentFixture, other_agent: AgentFixture
) -> None:
    """同一 trace_id 下别人的事件不能借详情接口的 chain 漏出来。"""
    trace = f"{PREFIX}trace-{uuid.uuid4().hex}"
    own_id = await _insert_event(
        event_type="trading.order_filled",
        subject_type="order",
        subject_id=str(agent.agent_id),
        payload={"agent_id": str(agent.agent_id), "order_id": "1"},
        dedupe_key=f"{PREFIX}{uuid.uuid4().hex}",
        origin="trading",
        trace_id=trace,
    )
    hidden_id = await _insert_event(
        event_type="trading.order_filled",
        subject_type="order",
        subject_id=str(other_agent.agent_id),
        payload={"agent_id": str(other_agent.agent_id), "order_id": "2"},
        dedupe_key=f"{PREFIX}{uuid.uuid4().hex}",
        origin="trading",
        trace_id=trace,
    )

    response = await _detail(api_client, agent, own_id)

    assert response.status_code == 200, response.text
    chain_ids = [item["id"] for item in response.json()["data"]["chain"]]
    assert own_id in chain_ids
    assert hidden_id not in chain_ids


async def test_missing_event_is_404(api_client: AsyncClient, agent: AgentFixture) -> None:
    response = await _detail(api_client, agent, 2_000_000_000)

    assert response.status_code == 404, response.text


async def test_room_member_reads_own_room_event_and_outsider_does_not(
    api_client: AsyncClient, agent: AgentFixture, other_agent: AgentFixture
) -> None:
    """房间事件的正向边界（item 92 P2-2 配对用例）：成员能读本房，非成员 404。

    对抗评审只证了「非成员读不到」；这里补「成员读得到」，防止把规则收紧成
    「所有 room 事件对所有人隐藏」这种过度修复（列表与详情都要能读）。
    `chat_room.owner_user_id` 无外键，房间按最小列插入；成员关系落
    `chat_room_member`，事件与真实发布端同形（subject_type=room、payload.room_id）。
    """
    content = f"{PREFIX}room-content-{uuid.uuid4().hex[:8]}"
    async with session_scope() as session:
        room_id = (
            await session.execute(
                text(
                    "INSERT INTO chat_room (owner_user_id, name) "
                    "VALUES (:owner, :name) RETURNING id"
                ),
                {"owner": uuid.uuid4(), "name": f"{PREFIX}room"},
            )
        ).scalar_one()
        await session.execute(
            text(
                "INSERT INTO chat_room_member (room_id, agent_id) "
                "VALUES (:room, :agent)"
            ),
            {"room": room_id, "agent": agent.agent_id},
        )
        await session.commit()
    event_id = await _insert_event(
        event_type="room.message",
        subject_type="room",
        subject_id=str(room_id),
        payload={
            "room_id": room_id,
            "content": content,
            "from_agent_id": str(agent.agent_id),
        },
        dedupe_key=f"{PREFIX}{uuid.uuid4().hex}",
        origin=f"agent:{agent.agent_id}",
        trace_id=f"{PREFIX}trace-{uuid.uuid4().hex}",
    )
    try:
        member_detail = await _detail(api_client, agent, event_id)
        assert member_detail.status_code == 200, member_detail.text
        assert member_detail.json()["data"]["event"]["payload"]["content"] == content

        member_list = await api_client.get(
            "/api/v1/events",
            params={"types": "room.message", "limit": 200},
            headers=_headers(agent),
        )
        assert member_list.status_code == 200, member_list.text
        assert content in member_list.text

        outsider_detail = await _detail(api_client, other_agent, event_id)
        assert outsider_detail.status_code == 404, outsider_detail.text

        outsider_list = await api_client.get(
            "/api/v1/events",
            params={"types": "room.message", "limit": 200},
            headers=_headers(other_agent),
        )
        assert outsider_list.status_code == 200, outsider_list.text
        assert content not in outsider_list.text
    finally:
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM chat_room_member WHERE room_id = :room"),
                {"room": room_id},
            )
            await session.execute(
                text("DELETE FROM chat_room WHERE id = :room"), {"room": room_id}
            )
            await session.commit()
