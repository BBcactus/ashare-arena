"""服务端对话队列真库 / 路由契约（isolated test DB）。

覆盖：
- 单聊 `/messages` 持久入队 + `client_message_id` 幂等（重复请求不重复事件/唤醒/队列项）；
- 运行中（已有未收尾 wake）新消息留在 `queued`，不可被 listener 当成 pending 提前消费；
- 队列列表 / 取消 / 重试（仅未派发），跨 agent 隔离；
- 合并模式预算：不超上限才合并、超预算顺延、绝不静默截断；合并事件保留源消息 id 与分隔符；
- 派发后 wake 收尾 / 服务重启：`recover_chat_queues` 继续派发且不重复；租约过期回收/失败；
- 群聊 `/rooms/{id}/messages` 逐条入队、跨房间隔离、`@all` 每人一项、队列 API 契约与审计。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.agent.application.chat import batch_id_for
from app.agent.application.chat_queue import (
    DispatchChatQueue,
    EnqueueDirectMessage,
    advance_chat_queue,
    recover_chat_queues,
)
from app.agent.domain.chat_queue import MAX_DISPATCH_ATTEMPTS as MAX_ATTEMPTS
from app.agent.infrastructure.chat_queue_repository import SqlChatQueueRepository
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.core.config import settings
from app.shared.events.application.publish import PublishEvent
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.jwt import encode_token

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)


class ChatFixture(NamedTuple):
    agent_a: uuid.UUID
    agent_b: uuid.UUID
    principal_a: uuid.UUID
    principal_b: uuid.UUID
    owner_user_id: uuid.UUID
    owner_principal_id: uuid.UUID
    apikey_a: str
    apikey_b: str
    jwt: str
    name_a: str
    name_b: str
    room_id: int
    other_room_id: int


async def _require_db() -> None:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1 from chat_queue_item limit 1"))
            await session.execute(text("select 1 from wake_queue limit 1"))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"chat queue 真库用例需要 Postgres + alembic head：{exc}")


async def _create_fixture() -> ChatFixture:
    from app.identity.application.agents import IssueApiKey
    from app.identity.infrastructure.sql_repository import SqlIdentityRepository

    tag = f"q{uuid.uuid4().hex[:10]}"
    name_a, name_b = f"{tag}a", f"{tag}b"
    async with session_scope() as session:
        owner_principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) VALUES ('user', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        owner_user_id = (
            await session.execute(
                text(
                    "INSERT INTO user_account (principal_id, username, password_hash, display_name, status) "
                    "VALUES (:pid, :username, 'x', :tag, 'active') RETURNING id"
                ),
                {"pid": owner_principal_id, "username": tag, "tag": tag},
            )
        ).scalar_one()

        agent_ids: list[uuid.UUID] = []
        principal_ids: list[uuid.UUID] = []
        for name in (name_a, name_b):
            pid = (
                await session.execute(
                    text(
                        "INSERT INTO principal (kind, display_name) VALUES ('agent', :name) RETURNING id"
                    ),
                    {"name": name},
                )
            ).scalar_one()
            aid = (
                await session.execute(
                    text(
                        "INSERT INTO agent (principal_id, name, role, memory_namespace, owner_user_id, status) "
                        "VALUES (:pid, :name, '稳健打板手', :ns, :owner, 'active') RETURNING id"
                    ),
                    {"pid": pid, "name": name, "ns": f"agent.{name}", "owner": owner_user_id},
                )
            ).scalar_one()
            await session.execute(
                text(
                    "INSERT INTO wake_policy (agent_id, \"on\") "
                    "VALUES (:aid, '[\"human.directive\"]'::jsonb)"
                ),
                {"aid": aid},
            )
            agent_ids.append(aid)
            principal_ids.append(pid)

        room_id = (
            await session.execute(
                text(
                    "INSERT INTO chat_room (owner_user_id, name) VALUES (:uid, :name) RETURNING id"
                ),
                {"uid": owner_user_id, "name": f"{tag}-room"},
            )
        ).scalar_one()
        other_room_id = (
            await session.execute(
                text(
                    "INSERT INTO chat_room (owner_user_id, name) VALUES (:uid, :name) RETURNING id"
                ),
                {"uid": owner_user_id, "name": f"{tag}-other"},
            )
        ).scalar_one()
        for aid in agent_ids:
            await session.execute(
                text(
                    "INSERT INTO chat_room_member (room_id, agent_id) VALUES (:rid, :aid) "
                    "ON CONFLICT DO NOTHING"
                ),
                {"rid": room_id, "aid": aid},
            )

        apikeys: list[str] = []
        for aid in agent_ids:
            key, _ = await IssueApiKey(SqlIdentityRepository(session)).execute(
                agent_id=aid, name=f"{tag}-{len(apikeys)}", ttl_days=1
            )
            apikeys.append(key)
        await session.commit()

    jwt, _ = encode_token(
        subject=owner_principal_id,
        claims={"uid": str(owner_user_id), "name": tag},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
    )
    return ChatFixture(
        agent_a=agent_ids[0],
        agent_b=agent_ids[1],
        principal_a=principal_ids[0],
        principal_b=principal_ids[1],
        owner_user_id=owner_user_id,
        owner_principal_id=owner_principal_id,
        apikey_a=apikeys[0],
        apikey_b=apikeys[1],
        jwt=jwt,
        name_a=name_a,
        name_b=name_b,
        room_id=room_id,
        other_room_id=other_room_id,
    )


async def _drop(fx: ChatFixture) -> None:
    params = {
        "a": fx.agent_a,
        "b": fx.agent_b,
        "as": str(fx.agent_a),
        "bs": str(fx.agent_b),
        "pa": fx.principal_a,
        "pb": fx.principal_b,
        "op": fx.owner_principal_id,
        "uid": fx.owner_user_id,
        "us": str(fx.owner_user_id),
        "r1": fx.room_id,
        "r2": fx.other_room_id,
    }
    statements = [
        "DELETE FROM chat_queue_item WHERE agent_id IN (:a, :b) OR room_id IN (:r1, :r2)",
        "DELETE FROM run_record WHERE agent_id IN (:a, :b)",
        "DELETE FROM wake_queue WHERE agent_id IN (:a, :b)",
        "DELETE FROM subscription_skip WHERE agent_id IN (:a, :b)",
        "DELETE FROM event WHERE subject_type = 'agent' AND subject_id IN (:as, :bs)",
        "DELETE FROM audit_log WHERE actor_id IN (:as, :bs, :us)",
        "DELETE FROM agent_conversation WHERE agent_id IN (:a, :b)",
        "DELETE FROM chat_message WHERE agent_id IN (:a, :b)",
        "DELETE FROM chat_room_member WHERE room_id IN (:r1, :r2)",
        "DELETE FROM chat_room_message WHERE room_id IN (:r1, :r2)",
        "DELETE FROM chat_room WHERE id IN (:r1, :r2)",
        "DELETE FROM wake_policy WHERE agent_id IN (:a, :b)",
        "DELETE FROM apikey WHERE principal_id IN (:pa, :pb)",
        "DELETE FROM agent WHERE id IN (:a, :b)",
        "DELETE FROM user_account WHERE id = :uid",
        "DELETE FROM principal WHERE id IN (:pa, :pb, :op)",
    ]
    async with session_scope() as session:
        for sql in statements:
            await session.execute(text(sql), params)
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def chat_fixture(api_client: AsyncClient) -> AsyncIterator[ChatFixture]:
    await _require_db()
    fx = await _create_fixture()
    try:
        yield fx
    finally:
        await _drop(fx)


def _owner_headers(fx: ChatFixture, agent_id: uuid.UUID) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {fx.jwt}",
        "X-Arena-Agent": str(agent_id),
    }


def _api_key_headers(apikey: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {apikey}"}


def _user_headers(fx: ChatFixture) -> dict[str, str]:
    return {"Authorization": f"Bearer {fx.jwt}"}


async def _queue_rows(agent_id: uuid.UUID, *, room_id: int | None = None) -> list[dict]:
    where = "agent_id = :aid AND room_id IS NOT DISTINCT FROM :rid"
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(f"SELECT * FROM chat_queue_item WHERE {where} ORDER BY id"),
                {"aid": agent_id, "rid": room_id},
            )
        ).mappings().all()
    return [dict(r) for r in rows]


async def _events(agent_id: uuid.UUID) -> list[dict]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT id, type, origin, dedupe_key, payload FROM event "
                    "WHERE subject_type = 'agent' AND subject_id = :aid AND type = 'human.directive' "
                    "ORDER BY id"
                ),
                {"aid": str(agent_id)},
            )
        ).mappings().all()
    return [dict(r) for r in rows]


async def _wake_rows(agent_id: uuid.UUID) -> list[dict]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text("SELECT id, status, event_id FROM wake_queue WHERE agent_id = :aid ORDER BY id"),
                {"aid": agent_id},
            )
        ).mappings().all()
    return [dict(r) for r in rows]


async def _release_wakes(agent_id: uuid.UUID) -> None:
    """模拟 listener 完成唤醒（真 listener 在本片禁止编辑，这里只释放阻塞条件）。"""
    async with session_scope() as session:
        await session.execute(
            text("UPDATE wake_queue SET status = 'done' WHERE agent_id = :aid"),
            {"aid": agent_id},
        )
        await session.commit()


# ------------------------------------------------------- DM 持久队列 / 幂等 / 取消 / 隔离


async def test_dm_enqueue_idempotent_busy_queue_cancel_contract(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    fx = chat_fixture
    headers = _owner_headers(fx, fx.agent_a)
    cmid1 = f"cm1-{uuid.uuid4().hex}"

    first = await api_client.post(
        "/api/v1/messages",
        json={"content": "第一条", "client_message_id": cmid1, "queue_mode": "one-by-one"},
        headers=headers,
    )
    assert first.status_code == 200, first.text
    fact = first.json()["data"]["fact"]
    assert fact["deduped"] is False
    assert fact["dispatched"] is True
    assert fact["event_id"] is not None
    assert fact["batch_id"] == batch_id_for(cmid1)
    assert fact["queue"]["status"] == "sent"
    assert fact["queue"]["client_message_id"] == cmid1
    message_id = fact["message"]["id"]

    rows = await _queue_rows(fx.agent_a)
    assert len(rows) == 1
    assert rows[0]["status"] == "sent"
    assert rows[0]["attempts"] == 1
    events = await _events(fx.agent_a)
    assert len(events) == 1
    assert events[0]["dedupe_key"] == f"directive:{message_id}"
    assert events[0]["origin"] == f"human:{fx.agent_a}"
    assert events[0]["payload"]["content"] == "第一条"
    assert len(await _wake_rows(fx.agent_a)) == 1

    # 重复提交同 client_message_id：幂等命中，不新建消息/事件/唤醒/队列项
    replay = await api_client.post(
        "/api/v1/messages",
        json={"content": "第一条（重复提交）", "client_message_id": cmid1},
        headers=headers,
    )
    assert replay.status_code == 200, replay.text
    replay_fact = replay.json()["data"]["fact"]
    assert replay_fact["deduped"] is True
    assert replay_fact["message"]["id"] == message_id
    assert replay_fact["queue"]["id"] == fact["queue"]["id"]
    assert replay_fact["queue"]["status"] == "sent"
    assert len(await _queue_rows(fx.agent_a)) == 1
    assert len(await _events(fx.agent_a)) == 1
    assert len(await _wake_rows(fx.agent_a)) == 1

    # 当前轮唤醒未收尾：新消息留在 queued，不提前发布事件
    cmid2 = f"cm2-{uuid.uuid4().hex}"
    busy = await api_client.post(
        "/api/v1/messages",
        json={"content": "等当前轮完成", "client_message_id": cmid2},
        headers=headers,
    )
    assert busy.status_code == 200, busy.text
    busy_fact = busy.json()["data"]["fact"]
    assert busy_fact["deduped"] is False
    assert busy_fact["dispatched"] is False
    assert busy_fact["dispatch_reason"] == "busy"
    assert busy_fact["queue"]["status"] == "queued"
    assert busy_fact["queue"]["can_cancel"] is True
    assert busy_fact["queue"]["can_retry"] is False
    assert len(await _events(fx.agent_a)) == 1
    queued_id = busy_fact["queue"]["id"]

    # 未派发的队列消息不能提前出现在 listener 的 pending 里（避免被旧 listener 提前合并）
    pending = await api_client.get(
        "/api/v1/chat/pending", headers=_api_key_headers(fx.apikey_a)
    )
    assert pending.status_code == 200, pending.text
    pending_items = pending.json()["data"]["fact"]["items"]
    assert [i["content"] for i in pending_items] == ["第一条"]

    # 队列列表契约（仅未终结状态）
    listed = await api_client.get("/api/v1/chat/queue", headers=headers)
    assert listed.status_code == 200, listed.text
    q_fact = listed.json()["data"]["fact"]
    assert q_fact["count"] == 1
    assert [i["id"] for i in q_fact["items"]] == [queued_id]
    assert q_fact["items"][0]["status"] == "queued"
    assert q_fact["items"][0]["content"] == "等当前轮完成"

    # agent 隔离：别的 agent 看不到也取消不了
    other_headers = _owner_headers(fx, fx.agent_b)
    other_queue = await api_client.get("/api/v1/chat/queue", headers=other_headers)
    assert other_queue.status_code == 200
    assert other_queue.json()["data"]["fact"]["count"] == 0
    foreign_cancel = await api_client.post(
        f"/api/v1/chat/queue/{queued_id}/cancel", headers=other_headers
    )
    assert foreign_cancel.status_code == 404
    assert foreign_cancel.json()["data"]["code"] == "chat.queue_not_found"

    # 失败/已发送/取消的状态约束
    sent_cancel = await api_client.post(
        f"/api/v1/chat/queue/{fact['queue']['id']}/cancel", headers=headers
    )
    assert sent_cancel.status_code == 409
    assert sent_cancel.json()["data"]["code"] == "chat.queue_already_sent"
    queued_retry = await api_client.post(
        f"/api/v1/chat/queue/{queued_id}/retry", headers=headers
    )
    assert queued_retry.status_code == 409
    assert queued_retry.json()["data"]["code"] == "chat.queue_not_failed"

    cancelled = await api_client.post(
        f"/api/v1/chat/queue/{queued_id}/cancel", headers=headers
    )
    assert cancelled.status_code == 200, cancelled.text
    c_fact = cancelled.json()["data"]["fact"]
    assert c_fact["cancelled"] is True
    assert c_fact["item"]["status"] == "cancelled"
    again = await api_client.post(
        f"/api/v1/chat/queue/{queued_id}/cancel", headers=headers
    )
    assert again.status_code == 200
    assert again.json()["data"]["fact"]["cancelled"] is False
    retry_cancelled = await api_client.post(
        f"/api/v1/chat/queue/{queued_id}/retry", headers=headers
    )
    assert retry_cancelled.status_code == 409
    assert retry_cancelled.json()["data"]["code"] == "chat.queue_cancelled"

    # 取消后默认队列为空；带 status 过滤仍可查终态；同 cmid 重放不会复活
    active = await api_client.get("/api/v1/chat/queue", headers=headers)
    assert active.json()["data"]["fact"]["count"] == 0
    cancelled_list = await api_client.get(
        "/api/v1/chat/queue", params={"status": "cancelled"}, headers=headers
    )
    assert [i["id"] for i in cancelled_list.json()["data"]["fact"]["items"]] == [queued_id]
    replay_cancelled = await api_client.post(
        "/api/v1/messages",
        json={"content": "等当前轮完成", "client_message_id": cmid2},
        headers=headers,
    )
    assert replay_cancelled.status_code == 200
    rc_fact = replay_cancelled.json()["data"]["fact"]
    assert rc_fact["deduped"] is True
    assert rc_fact["queue"]["status"] == "cancelled"
    assert rc_fact["queued"] is False
    assert len(await _queue_rows(fx.agent_a)) == 2
    assert len(await _events(fx.agent_a)) == 1


# ------------------------------------------------------- 合并预算 / 重启恢复 / 失败重试 / 租约


async def _enqueue_direct(
    agent_id: uuid.UUID,
    content: str,
    cmid: str,
    *,
    queue_mode: str = "one-by-one",
) -> dict:
    async with session_scope() as session:
        fact = await EnqueueDirectMessage(
            SqlAgentRepository(session), SqlChatQueueRepository(session)
        ).execute(
            agent_id=agent_id,
            content=content,
            client_message_id=cmid,
            queue_mode=queue_mode,
        )
        await session.commit()
    return fact


async def test_concurrent_same_client_message_id_from_two_tabs_is_idempotent(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """两个标签页同时提交同一条草稿（同 client_message_id）：只落一条消息/队列项/事件。"""
    import asyncio

    fx = chat_fixture
    headers = _owner_headers(fx, fx.agent_a)
    cmid = f"tab-{uuid.uuid4().hex}"
    payload = {"content": "两个标签页同时发", "client_message_id": cmid}
    responses = await asyncio.gather(
        api_client.post("/api/v1/messages", json=payload, headers=headers),
        api_client.post("/api/v1/messages", json=payload, headers=headers),
    )
    assert [r.status_code for r in responses] == [200, 200], [r.text for r in responses]
    facts = [r.json()["data"]["fact"] for r in responses]
    assert sorted(f["deduped"] for f in facts) == [False, True]
    assert facts[0]["message"]["id"] == facts[1]["message"]["id"]
    assert facts[0]["queue"]["id"] == facts[1]["queue"]["id"]
    assert len(await _queue_rows(fx.agent_a)) == 1
    events = await _events(fx.agent_a)
    assert len(events) == 1
    assert events[0]["dedupe_key"] == f"directive:{facts[0]['message']['id']}"


async def test_merged_dm_preserves_sources_and_recovers_after_restart(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    fx = chat_fixture
    f1 = await _enqueue_direct(fx.agent_a, "第一条", f"m1-{uuid.uuid4().hex}", queue_mode="merged")
    f2 = await _enqueue_direct(fx.agent_a, "第二条", f"m2-{uuid.uuid4().hex}", queue_mode="merged")
    f3 = await _enqueue_direct(
        fx.agent_a, "丙" * 3990, f"m3-{uuid.uuid4().hex}", queue_mode="merged"
    )
    id1, id2, id3 = f1["queue"]["id"], f2["queue"]["id"], f3["queue"]["id"]

    dispatch = await advance_chat_queue(fx.agent_a)
    assert dispatch["dispatched"] is True
    assert dispatch["merged"] is True
    assert dispatch["queue_item_ids"] == [id1, id2]
    assert dispatch["batch_id"] == batch_id_for(f2["message"]["client_message_id"])
    assert dispatch["items"][0]["status"] == "sent"
    assert dispatch["items"][1]["status"] == "sent"

    events = await _events(fx.agent_a)
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["merged_message_ids"] == [f1["message"]["id"], f2["message"]["id"]]
    assert payload["merged_batch_ids"] == [batch_id_for(f1["message"]["client_message_id"]), batch_id_for(f2["message"]["client_message_id"])]
    assert payload["message_id"] == f2["message"]["id"]
    assert [d["content"] for d in payload["directives"]] == ["第一条", "第二条"]
    assert "\n\n" in payload["content"]
    assert payload["content"].endswith("第二条")
    rows = await _queue_rows(fx.agent_a)
    assert [(r["id"], r["status"]) for r in rows] == [
        (id1, "sent"),
        (id2, "sent"),
        (id3, "queued"),
    ]
    assert rows[0]["event_id"] == rows[1]["event_id"] == events[0]["id"]
    assert rows[0]["dispatch_batch_id"] == payload["batch_id"]

    # 第三条若与已发组合并会超预算：始终单独保留完整内容，不静默截断
    await _release_wakes(fx.agent_a)
    recovered = await recover_chat_queues()
    assert recovered["dispatched"] >= 1
    rows = await _queue_rows(fx.agent_a)
    assert rows[2]["status"] == "sent"
    events = await _events(fx.agent_a)
    assert len(events) == 2
    assert events[1]["payload"]["content"] == "丙" * 3990
    assert "merged_message_ids" not in events[1]["payload"]

    # 再恢复一次（模拟重启后扫描）：无重复事件/唤醒
    wakes_before = len(await _wake_rows(fx.agent_a))
    again = await recover_chat_queues()
    assert again["dispatched"] == 0
    assert len(await _events(fx.agent_a)) == 2
    assert len(await _wake_rows(fx.agent_a)) == wakes_before


async def test_merged_budget_defers_without_truncating(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    fx = chat_fixture
    first_text = "甲" * 1990
    second_text = "乙" * 1990
    f1 = await _enqueue_direct(fx.agent_a, first_text, f"b1-{uuid.uuid4().hex}", queue_mode="merged")
    f2 = await _enqueue_direct(fx.agent_a, second_text, f"b2-{uuid.uuid4().hex}", queue_mode="merged")

    dispatch = await advance_chat_queue(fx.agent_a)
    assert dispatch["dispatched"] is True
    assert dispatch["merged"] is False
    assert dispatch["queue_item_ids"] == [f1["queue"]["id"]]
    events = await _events(fx.agent_a)
    assert len(events) == 1
    assert events[0]["payload"]["content"] == first_text
    assert "merged_message_ids" not in events[0]["payload"]
    rows = await _queue_rows(fx.agent_a)
    assert [(r["id"], r["status"]) for r in rows] == [
        (f1["queue"]["id"], "sent"),
        (f2["queue"]["id"], "queued"),
    ]

    await _release_wakes(fx.agent_a)
    second = await advance_chat_queue(fx.agent_a)
    assert second["dispatched"] is True
    assert second["merged"] is False
    events = await _events(fx.agent_a)
    assert [e["payload"]["content"] for e in events] == [first_text, second_text]


async def test_dispatch_failure_retry_and_lease_recovery(
    api_client: AsyncClient, chat_fixture: ChatFixture, monkeypatch
) -> None:
    fx = chat_fixture
    headers = _owner_headers(fx, fx.agent_a)
    fact = await _enqueue_direct(fx.agent_a, "可重试", f"f1-{uuid.uuid4().hex}")
    item_id = fact["queue"]["id"]

    async def _boom(self, event, *, now=None, commit=True):
        raise InvalidArgument("模拟派发校验失败", code="chat.queue_test_failure")

    monkeypatch.setattr(PublishEvent, "execute", _boom)
    failed = await advance_chat_queue(fx.agent_a)
    assert failed["dispatched"] is False
    assert failed["reason"] == "failed"
    assert failed["error"]["code"] == "chat.queue_test_failure"
    rows = await _queue_rows(fx.agent_a)
    assert rows[0]["status"] == "failed"
    assert rows[0]["error_code"] == "chat.queue_test_failure"
    assert len(await _events(fx.agent_a)) == 0

    monkeypatch.undo()
    # 路由重试：failed→queued 并立即派发（不重复投递）
    retried = await api_client.post(f"/api/v1/chat/queue/{item_id}/retry", headers=headers)
    assert retried.status_code == 200, retried.text
    r_fact = retried.json()["data"]["fact"]
    assert r_fact["item"]["status"] == "sent"
    assert r_fact["dispatched"] is True
    assert r_fact["item"]["attempts"] == 1
    assert len(await _events(fx.agent_a)) == 1
    replay = await api_client.post(f"/api/v1/chat/queue/{item_id}/retry", headers=headers)
    assert replay.status_code == 409
    assert replay.json()["data"]["code"] == "chat.queue_already_sent"
    assert len(await _events(fx.agent_a)) == 1

    # 租约过期回收/耗尽：claimed 租约不并发派发，过期后重试，达到最大次数失败
    await _release_wakes(fx.agent_a)
    second = await _enqueue_direct(fx.agent_a, "租约恢复", f"l1-{uuid.uuid4().hex}")
    second_id = second["queue"]["id"]
    async with session_scope() as session:
        queue = SqlChatQueueRepository(session)
        t0 = datetime.now(UTC)
        claimed = await queue.claim_items([second_id], now=t0, lease_seconds=60)
        assert claimed[0].status == "claimed"
        await session.commit()
    for _ in range(MAX_ATTEMPTS - 1):
        async with session_scope() as session:
            queue = SqlChatQueueRepository(session)
            expired = await queue.expire_claims(
                fx.agent_a, now=datetime.now(UTC) + timedelta(seconds=120), max_attempts=MAX_ATTEMPTS
            )
            assert expired and expired[0].status == "queued"
            await queue.claim_items([second_id], now=datetime.now(UTC), lease_seconds=60)
            await session.commit()
    async with session_scope() as session:
        queue = SqlChatQueueRepository(session)
        exhausted = await queue.expire_claims(
            fx.agent_a,
            now=datetime.now(UTC) + timedelta(seconds=120),
            max_attempts=MAX_ATTEMPTS,
        )
        assert exhausted[0].status == "failed"
        assert exhausted[0].error_code == "chat.queue_dispatch_failed"
        await session.commit()
    expired_dispatch = await advance_chat_queue(fx.agent_a)
    assert expired_dispatch["dispatched"] is False
    assert expired_dispatch["reason"] == "blocked"
    assert expired_dispatch["blocked_by"]["status"] == "failed"

    retry = await api_client.post(f"/api/v1/chat/queue/{second_id}/retry", headers=headers)
    assert retry.status_code == 200, retry.text
    assert retry.json()["data"]["fact"]["item"]["status"] == "sent"
    assert len(await _events(fx.agent_a)) == 2


async def test_real_dispatch_serializes_and_does_not_duplicate(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """并发触发两次 dispatch：只允许一次派发，同一 agent 不出现并发 wake/重复事件。"""
    fx = chat_fixture
    f1 = await _enqueue_direct(fx.agent_a, "并发一", f"c1-{uuid.uuid4().hex}")
    f2 = await _enqueue_direct(fx.agent_a, "并发二", f"c2-{uuid.uuid4().hex}")
    import asyncio

    results = await asyncio.gather(
        DispatchChatQueue().execute(fx.agent_a),
        DispatchChatQueue().execute(fx.agent_a),
    )
    assert sum(1 for r in results if r.get("dispatched")) == 1
    events = await _events(fx.agent_a)
    assert len(events) == 1
    rows = await _queue_rows(fx.agent_a)
    statuses = {r["id"]: r["status"] for r in rows}
    assert statuses[f1["queue"]["id"]] == "sent"
    assert statuses[f2["queue"]["id"]] == "queued"
    # 第二条只有在第一轮 wake 收尾后才能派发
    await _release_wakes(fx.agent_a)
    second = await advance_chat_queue(fx.agent_a)
    assert second["dispatched"] is True
    assert len(await _events(fx.agent_a)) == 2


# ------------------------------------------------------- 群聊队列 API / 隔离


async def test_room_queue_contract_one_by_one_isolation_and_permissions(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    fx = chat_fixture
    headers = _user_headers(fx)
    cmid1 = f"r1-{uuid.uuid4().hex}"

    first = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/messages",
        json={"content": f"@{fx.name_a} 房间第一条", "client_message_id": cmid1},
        headers=headers,
    )
    assert first.status_code == 200, first.text
    fact = first.json()["data"]["fact"]
    assert len(fact["queue_items"]) == 1
    q1 = fact["queue_items"][0]
    assert q1["agent_id"] == str(fx.agent_a)
    assert q1["scope"] == "room"
    assert q1["room_id"] == fx.room_id
    assert q1["mode"] == "one-by-one"
    assert q1["status"] == "sent"
    assert "dispatched" not in q1
    assert fact["dispatched"] is True
    assert fact["woken_agents"] == [str(fx.agent_a)]
    assert fact["message"]["meta"]["client_message_id"] == cmid1
    room_rows = await _queue_rows(fx.agent_a, room_id=fx.room_id)
    assert len(room_rows) == 1 and room_rows[0]["status"] == "sent"
    events = await _events(fx.agent_a)
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["room_id"] == fx.room_id
    assert payload["batch_id"] == f"room{fx.room_id}-{cmid1}-{fx.agent_a}"
    assert events[0]["dedupe_key"] == f"room-directive:{fact['message']['id']}:{fx.agent_a}"
    # 群聊不落单聊 chat_message
    assert await _events(fx.agent_b) == []

    # 同 client_message_id 幂等：不新建房间消息/队列项/事件
    replay = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/messages",
        json={"content": f"@{fx.name_a} 房间第一条", "client_message_id": cmid1},
        headers=headers,
    )
    assert replay.status_code == 200, replay.text
    r_fact = replay.json()["data"]["fact"]
    assert r_fact["deduped"] is True
    assert r_fact["message"]["id"] == fact["message"]["id"]
    assert len(await _queue_rows(fx.agent_a, room_id=fx.room_id)) == 1
    assert len(await _events(fx.agent_a)) == 1

    # @all：每个成员 agent 各自一条 one-by-one 队列项；A 的 wake 未收尾→queued，B 空闲→sent
    cmid2 = f"r2-{uuid.uuid4().hex}"
    mention_all = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/messages",
        json={"content": "@all 通知", "client_message_id": cmid2},
        headers=headers,
    )
    assert mention_all.status_code == 200, mention_all.text
    m_fact = mention_all.json()["data"]["fact"]
    by_agent = {q["agent_id"]: q for q in m_fact["queue_items"]}
    assert set(by_agent) == {str(fx.agent_a), str(fx.agent_b)}
    assert by_agent[str(fx.agent_a)]["status"] == "queued"
    assert by_agent[str(fx.agent_b)]["status"] == "sent"
    assert by_agent[str(fx.agent_a)]["mode"] == by_agent[str(fx.agent_b)]["mode"] == "one-by-one"
    assert len(await _events(fx.agent_a)) == 1
    assert len(await _events(fx.agent_b)) == 1

    # 房间队列列表只列未终结项，按 agent 隔离 room_id 过滤
    listed = await api_client.get(f"/api/v1/rooms/{fx.room_id}/queue", headers=headers)
    assert listed.status_code == 200, listed.text
    q_fact = listed.json()["data"]["fact"]
    assert [i["id"] for i in q_fact["items"]] == [by_agent[str(fx.agent_a)]["id"]]
    assert q_fact["items"][0]["status"] == "queued"

    queued_id = by_agent[str(fx.agent_a)]["id"]
    # 跨房间/不存在一律 404，不泄露存在性
    other_list = await api_client.get(f"/api/v1/rooms/{fx.other_room_id}/queue", headers=headers)
    assert other_list.status_code == 200
    assert other_list.json()["data"]["fact"]["count"] == 0
    wrong_room_cancel = await api_client.post(
        f"/api/v1/rooms/{fx.other_room_id}/queue/{queued_id}/cancel", headers=headers
    )
    assert wrong_room_cancel.status_code == 404
    assert wrong_room_cancel.json()["data"]["code"] == "chat.queue_not_found"
    # 未认证访问被拒
    anon = await api_client.get(f"/api/v1/rooms/{fx.room_id}/queue")
    assert anon.status_code == 401

    # 取消未派发项
    cancelled = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/queue/{queued_id}/cancel", headers=headers
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["data"]["fact"]["item"]["status"] == "cancelled"

    # 失败项重试：模拟服务端派发失败，清掉阻塞 wake 后通过房间路由重试立即派发
    await _release_wakes(fx.agent_a)
    cmid3 = f"r3-{uuid.uuid4().hex}"
    third = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/messages",
        json={"content": f"@{fx.name_a} 待重试", "client_message_id": cmid3},
        headers=headers,
    )
    assert third.status_code == 200
    third_item = third.json()["data"]["fact"]["queue_items"][0]
    assert third_item["status"] == "sent"
    assert len(await _events(fx.agent_a)) == 2
    # 把该已发项改回 failed 仅供路由重试契约验证（幂等 dedupe_key 不会重复事件）
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE chat_queue_item SET status = 'failed', error_code = 'chat.queue_test_failure', "
                "error_message = '模拟失败', event_id = NULL WHERE id = :id"
            ),
            {"id": third_item["id"]},
        )
        await session.execute(
            text("DELETE FROM event WHERE subject_type = 'agent' AND subject_id = :aid AND type = 'human.directive' AND dedupe_key = :k"),
            {
                "aid": str(fx.agent_a),
                "k": f"room-directive:{third.json()['data']['fact']['message']['id']}:{fx.agent_a}",
            },
        )
        await session.commit()
    await _release_wakes(fx.agent_a)
    retried = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/queue/{third_item['id']}/retry", headers=headers
    )
    assert retried.status_code == 200, retried.text
    retry_fact = retried.json()["data"]["fact"]
    assert retry_fact["item"]["status"] == "sent"
    assert retry_fact["dispatched"] is True
    assert len(await _events(fx.agent_a)) == 2
