"""服务端对话队列真库 / 路由契约（isolated test DB）。

覆盖：
- 单聊 `/messages` 持久入队 + `client_message_id` 幂等（重复请求不重复事件/唤醒/队列项）；
- 运行中（已有未收尾 wake）新消息留在 `queued`，不可被 listener 当成 pending 提前消费；
- 队列列表 / 取消 / 重试（仅未派发），跨 agent 隔离；
- 合并模式无字符上限：连续 queued 项全部同批合并、绝不静默截断；合并事件保留源消息 id 与分隔符；
- 派发后 wake 收尾 / 服务重启：`recover_chat_queues` 继续派发且不重复；租约过期回收/失败；
- 群聊 `/rooms/{id}/messages` 逐条入队、跨房间隔离、`@all` 每人一项、队列 API 契约与审计。
"""
from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.agent.application.attachments import AttachmentStore, chat_scope
from app.agent.application.chat import batch_id_for
from app.agent.application.chat_queue import (
    CancelChatQueueItem,
    DispatchChatQueue,
    EditChatQueueItem,
    EnqueueDirectMessage,
    ListChatQueue,
    PromoteChatQueueItem,
    advance_chat_queue,
    recover_chat_queues,
)
from app.agent.domain.chat_queue import MAX_DISPATCH_ATTEMPTS as MAX_ATTEMPTS
from app.agent.domain.chat_queue import MAX_PRIORITY_ITEMS_PER_AGENT
from app.agent.infrastructure.chat_queue_repository import SqlChatQueueRepository
from app.agent.infrastructure.chat_queue_scope import ChatQueueScope, sql_chat_queue_scope
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.core.config import settings
from app.shared.events.application.publish import PublishEvent
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict, InvalidArgument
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
            # 队列交付闸门要求 listener 心跳在线；夹具模拟健康常驻 listener。
            await session.execute(
                text(
                    "INSERT INTO bridge_channel "
                    "(agent_id, kind, endpoint, status, last_seen_at, listener_version, "
                    " capabilities, skill_version) "
                    "VALUES (:aid, 'listener', '', 'connected', now(), '', '[]'::jsonb, '')"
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
        "DELETE FROM bridge_channel WHERE agent_id IN (:a, :b)",
        "DELETE FROM subscription_skip WHERE agent_id IN (:a, :b)",
        "DELETE FROM event WHERE subject_type = 'agent' AND subject_id IN (:as, :bs)",
        "DELETE FROM audit_log WHERE actor_id IN (:as, :bs, :us)",
        "DELETE FROM agent_conversation WHERE agent_id IN (:a, :b)",
        (
            "DELETE FROM dm_attachment WHERE message_id IN ("
            "SELECT id FROM chat_message WHERE agent_id IN (:a, :b))"
        ),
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
    # 已 sent 的源消息是对话历史的一部分
    history = await api_client.get("/api/v1/chat/messages", headers=headers)
    assert history.status_code == 200, history.text
    assert [m["id"] for m in history.json()["data"]["fact"]["items"]] == [message_id]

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
    # 尚未投递的排队源消息只在队列面板出现，不能同时成为对话气泡（item 549）
    history = await api_client.get("/api/v1/chat/messages", headers=headers)
    assert history.status_code == 200, history.text
    assert [m["id"] for m in history.json()["data"]["fact"]["items"]] == [message_id]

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
    # 软取消留审计，但从未投递的源消息依旧不冒充对话气泡
    history = await api_client.get("/api/v1/chat/messages", headers=headers)
    assert [m["id"] for m in history.json()["data"]["fact"]["items"]] == [message_id]
    async with session_scope() as session:
        source_row = (
            await session.execute(
                text("SELECT content FROM chat_message WHERE id = :id"),
                {"id": busy_fact["message"]["id"]},
            )
        ).first()
    assert source_row is not None and source_row[0] == "等当前轮完成"


async def test_recall_cancels_only_undispatched_queue_items(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """撤回源消息：未派发的队列项软取消，已 sent 的不动；重复撤回幂等。"""
    fx = chat_fixture
    headers = _owner_headers(fx, fx.agent_a)

    # 第一条立即派发（sent），占住 A 的当前轮
    first = await api_client.post(
        "/api/v1/messages",
        json={"content": "第一条", "client_message_id": f"rc1-{uuid.uuid4().hex}"},
        headers=headers,
    )
    assert first.status_code == 200, first.text
    first_fact = first.json()["data"]["fact"]
    assert first_fact["queue"]["status"] == "sent"
    first_queue_id = first_fact["queue"]["id"]
    first_message_id = first_fact["message"]["id"]

    # 第二条因当前轮未收尾留在 queued（还没派发）
    busy = await api_client.post(
        "/api/v1/messages",
        json={
            "content": "发错了，别执行",
            "client_message_id": f"rc2-{uuid.uuid4().hex}",
        },
        headers=headers,
    )
    assert busy.status_code == 200, busy.text
    busy_fact = busy.json()["data"]["fact"]
    assert busy_fact["queue"]["status"] == "queued"
    queued_id = busy_fact["queue"]["id"]
    queued_message_id = busy_fact["message"]["id"]

    # 撤回未派发的源消息 → 对应队列项软取消
    recalled = await api_client.post(
        f"/api/v1/chat/messages/{queued_message_id}/recall", headers=headers
    )
    assert recalled.status_code == 200, recalled.text
    fact = recalled.json()["data"]["fact"]
    assert fact["cancelled_queue_item_ids"] == [queued_id]
    rows = {row["id"]: row for row in await _queue_rows(fx.agent_a)}
    assert rows[queued_id]["status"] == "cancelled"
    # 已派发的项不受撤回影响
    assert rows[first_queue_id]["status"] == "sent"

    # 重复撤回幂等：同一批已经取消过，不再重复报告
    again = await api_client.post(
        f"/api/v1/chat/messages/{queued_message_id}/recall", headers=headers
    )
    assert again.status_code == 200
    assert again.json()["data"]["fact"]["cancelled_queue_item_ids"] == []

    # 撤回已 sent 的源消息：队列状态保持 sent，没有可取消项
    sent_recall = await api_client.post(
        f"/api/v1/chat/messages/{first_message_id}/recall", headers=headers
    )
    assert sent_recall.status_code == 200
    assert sent_recall.json()["data"]["fact"]["cancelled_queue_item_ids"] == []
    assert {row["id"]: row for row in await _queue_rows(fx.agent_a)}[first_queue_id][
        "status"
    ] == "sent"


async def test_recall_leaves_claimed_queue_items_untouched(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """已 claimed（派发中）的队列项撤回不动：status 仍 claimed，不报取消 id（P2-3）。"""
    fx = chat_fixture
    headers = _owner_headers(fx, fx.agent_a)
    first = await api_client.post(
        "/api/v1/messages",
        json={"content": "占住当前轮", "client_message_id": f"cl1-{uuid.uuid4().hex}"},
        headers=headers,
    )
    assert first.status_code == 200, first.text
    queued = await api_client.post(
        "/api/v1/messages",
        json={"content": "派发中撤回", "client_message_id": f"cl2-{uuid.uuid4().hex}"},
        headers=headers,
    )
    assert queued.status_code == 200, queued.text
    queued_fact = queued.json()["data"]["fact"]
    queued_id = queued_fact["queue"]["id"]
    message_id = queued_fact["message"]["id"]
    async with session_scope() as session:
        queue = SqlChatQueueRepository(session)
        claimed = await queue.claim_items(
            [queued_id], now=datetime.now(UTC), lease_seconds=60
        )
        assert claimed[0].status == "claimed"
        await session.commit()

    recalled = await api_client.post(
        f"/api/v1/chat/messages/{message_id}/recall", headers=headers
    )
    assert recalled.status_code == 200, recalled.text
    fact = recalled.json()["data"]["fact"]
    assert fact["cancelled_queue_item_ids"] == []
    rows = {row["id"]: row for row in await _queue_rows(fx.agent_a)}
    # 已 claimed 的项不动（撤回不能假装打断正在派发的一轮）
    assert rows[queued_id]["status"] == "claimed"
    assert rows[queued_id]["cancelled_at"] is None


async def test_room_recall_cancels_undispatched_items_for_all_members(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """群聊撤回走真库 SQL：各成员排队的房间队列项一并软取消（P2-4）。"""
    fx = chat_fixture
    headers = _user_headers(fx)
    # 先分别 @A、@B 各一条：两个成员各占住一轮（sent）
    for idx, name in enumerate((fx.name_a, fx.name_b), start=1):
        warm = await api_client.post(
            f"/api/v1/rooms/{fx.room_id}/messages",
            json={
                "content": f"@{name} 占住当前轮 {idx}",
                "client_message_id": f"rr0{idx}-{uuid.uuid4().hex}",
            },
            headers=headers,
        )
        assert warm.status_code == 200, warm.text

    # 再 @all：A、B 都在忙 → 两个成员的房间队列项都 queued
    second = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/messages",
        json={"content": "@all 第二条", "client_message_id": f"rr2-{uuid.uuid4().hex}"},
        headers=headers,
    )
    assert second.status_code == 200, second.text
    second_fact = second.json()["data"]["fact"]
    second_by_agent = {q["agent_id"]: q for q in second_fact["queue_items"]}
    assert set(second_by_agent) == {str(fx.agent_a), str(fx.agent_b)}
    assert all(q["status"] == "queued" for q in second_by_agent.values())
    queued_ids = sorted(q["id"] for q in second_by_agent.values())

    recalled = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/messages/{second_fact['message']['id']}/recall",
        headers=headers,
    )
    assert recalled.status_code == 200, recalled.text
    recall_fact = recalled.json()["data"]["fact"]
    assert sorted(recall_fact["cancelled_queue_item_ids"]) == queued_ids
    rows_a = {r["id"]: r for r in await _queue_rows(fx.agent_a, room_id=fx.room_id)}
    rows_b = {r["id"]: r for r in await _queue_rows(fx.agent_b, room_id=fx.room_id)}
    for item_id in queued_ids:
        status = (rows_a.get(item_id) or rows_b.get(item_id))["status"]
        assert status == "cancelled"
    # 重复撤回幂等：同一批已取消，不再重复报告
    again = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/messages/{second_fact['message']['id']}/recall",
        headers=headers,
    )
    assert again.status_code == 200
    assert again.json()["data"]["fact"]["cancelled_queue_item_ids"] == []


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
    assert dispatch["queue_item_ids"] == [id1, id2, id3]
    assert dispatch["batch_id"] == batch_id_for(f3["message"]["client_message_id"])
    assert [item["status"] for item in dispatch["items"]] == ["sent", "sent", "sent"]

    events = await _events(fx.agent_a)
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["merged_message_ids"] == [
        f1["message"]["id"],
        f2["message"]["id"],
        f3["message"]["id"],
    ]
    assert payload["merged_batch_ids"] == [
        batch_id_for(f1["message"]["client_message_id"]),
        batch_id_for(f2["message"]["client_message_id"]),
        batch_id_for(f3["message"]["client_message_id"]),
    ]
    assert payload["message_id"] == f3["message"]["id"]
    assert [d["content"] for d in payload["directives"]] == ["第一条", "第二条", "丙" * 3990]
    assert "\n\n" in payload["content"]
    assert payload["content"].endswith("丙" * 3990)
    # 解除 4000 字上限后合并正文超过旧上限也完整送出，不截断
    assert len(payload["content"]) > 4000
    rows = await _queue_rows(fx.agent_a)
    assert [(r["id"], r["status"]) for r in rows] == [
        (id1, "sent"),
        (id2, "sent"),
        (id3, "sent"),
    ]
    assert rows[0]["event_id"] == rows[1]["event_id"] == rows[2]["event_id"] == events[0]["id"]
    assert rows[0]["dispatch_batch_id"] == payload["batch_id"]

    # 恢复扫描（模拟重启）：无重复事件/唤醒
    await _release_wakes(fx.agent_a)
    wakes_before = len(await _wake_rows(fx.agent_a))
    again = await recover_chat_queues()
    assert again["dispatched"] == 0
    assert len(await _events(fx.agent_a)) == 1
    assert len(await _wake_rows(fx.agent_a)) == wakes_before


async def test_merged_long_dm_merges_without_truncating(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """两条 1990 字长消息合并后超过旧 4000 上限：仍同批完整送出，不截断/不顺延。"""
    fx = chat_fixture
    first_text = "甲" * 1990 + "😀"
    second_text = "乙" * 1990 + "😀"
    f1 = await _enqueue_direct(fx.agent_a, first_text, f"b1-{uuid.uuid4().hex}", queue_mode="merged")
    f2 = await _enqueue_direct(fx.agent_a, second_text, f"b2-{uuid.uuid4().hex}", queue_mode="merged")

    dispatch = await advance_chat_queue(fx.agent_a)
    assert dispatch["dispatched"] is True
    assert dispatch["merged"] is True
    assert dispatch["queue_item_ids"] == [f1["queue"]["id"], f2["queue"]["id"]]
    events = await _events(fx.agent_a)
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["merged_message_ids"] == [f1["message"]["id"], f2["message"]["id"]]
    assert [d["content"] for d in payload["directives"]] == [first_text, second_text]
    assert payload["content"].endswith(second_text)
    assert len(payload["content"]) > 4000
    rows = await _queue_rows(fx.agent_a)
    assert [(r["id"], r["status"]) for r in rows] == [
        (f1["queue"]["id"], "sent"),
        (f2["queue"]["id"], "sent"),
    ]


async def test_long_text_and_unicode_payloads_are_accepted_end_to_end(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """it #545：DM >4000 / 群聊 >2000 且含 emoji 的正文经路由、落库、队列编辑、事件 payload 均不截断。"""
    fx = chat_fixture
    dm_headers = _owner_headers(fx, fx.agent_a)
    user_headers = _user_headers(fx)

    long_dm = "长" * 4001 + "😀🚀"
    sent = await api_client.post(
        "/api/v1/messages",
        json={"content": long_dm, "client_message_id": f"long1-{uuid.uuid4().hex}"},
        headers=dm_headers,
    )
    assert sent.status_code == 200, sent.text
    sent_fact = sent.json()["data"]["fact"]
    assert sent_fact["message"]["content"] == long_dm
    events = await _events(fx.agent_a)
    assert events[-1]["payload"]["content"] == long_dm

    # 当前轮 wake 未收尾：后续 DM / 群聊项进 queued，便于覆盖队列编辑路由的入参 schema
    queued_dm = await _enqueue_direct(
        fx.agent_a, "待编辑", f"long2-{uuid.uuid4().hex}", queue_mode="one-by-one"
    )
    long_dm_edit = "改" * 4500 + "🧪"
    dm_edited = await api_client.post(
        f"/api/v1/chat/queue/{queued_dm['queue']['id']}/edit",
        json={"content": long_dm_edit, "expected_version": 0},
        headers=dm_headers,
    )
    assert dm_edited.status_code == 200, dm_edited.text
    assert dm_edited.json()["data"]["fact"]["item"]["content"] == long_dm_edit

    long_room = "@" + fx.name_a + " " + "房" * 2001 + "😀"
    room_sent = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/messages",
        json={"content": long_room, "client_message_id": f"rlong1-{uuid.uuid4().hex}"},
        headers=user_headers,
    )
    assert room_sent.status_code == 200, room_sent.text
    room_fact = room_sent.json()["data"]["fact"]
    assert room_fact["message"]["content"] == long_room
    assert await _room_message_content(room_fact["message"]["id"]) == long_room
    room_q = room_fact["queue_items"][0]
    assert room_q["status"] == "queued"

    long_room_edit = "@" + fx.name_a + " " + "改房" * 1200 + "😀"
    room_edited = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/queue/{room_q['id']}/edit",
        json={"content": long_room_edit, "expected_version": room_q["version"]},
        headers=user_headers,
    )
    assert room_edited.status_code == 200, room_edited.text
    room_edit_fact = room_edited.json()["data"]["fact"]
    assert room_edit_fact["item"]["content"] == long_room_edit
    assert await _room_message_content(room_edit_fact["item"]["room_message_id"]) == long_room_edit

    # 派发队列项：事件 payload 拿到编辑后的完整长正文
    await _release_wakes(fx.agent_a)
    dispatched = await advance_chat_queue(fx.agent_a)
    assert dispatched["dispatched"] is True
    events = await _events(fx.agent_a)
    assert events[-1]["payload"]["content"] == long_dm_edit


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
    # @all 源消息对 A 仍 queued：整条消息不发到对话历史，只在队列面板逐 agent 呈现
    room_history = await api_client.get(
        f"/api/v1/rooms/{fx.room_id}/messages", headers=headers
    )
    assert room_history.status_code == 200, room_history.text
    assert [m["id"] for m in room_history.json()["data"]["fact"]["items"]] == [
        fact["message"]["id"]
    ]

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
    # A 的项取消后没有活动目标：B 已 sent 的那次投递让源消息成为正常历史（只出现一次）
    room_history = await api_client.get(
        f"/api/v1/rooms/{fx.room_id}/messages", headers=headers
    )
    assert [m["id"] for m in room_history.json()["data"]["fact"]["items"]] == [
        fact["message"]["id"],
        m_fact["message"]["id"],
    ]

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


# ------------------------------------------------------- 编辑 / 立即发送（优先下一项）/ 并发


async def _chat_message_content(message_id: int) -> str:
    async with session_scope() as session:
        row = (
            await session.execute(
                text("SELECT content FROM chat_message WHERE id = :id"),
                {"id": message_id},
            )
        ).first()
    assert row is not None
    return row[0]


async def _room_message_content(message_id: int) -> str:
    async with session_scope() as session:
        row = (
            await session.execute(
                text("SELECT content FROM chat_room_message WHERE id = :id"),
                {"id": message_id},
            )
        ).first()
    assert row is not None
    return row[0]


def _event_contents(events: list[dict]) -> list[str]:
    return [e["payload"]["content"] for e in events]


async def test_edit_promote_priority_fifo_does_not_interrupt_current_turn(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """当前轮运行中：编辑/立即发送不打断；当前轮收尾后优先项按提升时间 FIFO，再回普通队列。"""
    fx = chat_fixture
    headers = _owner_headers(fx, fx.agent_a)
    cmids = [f"p{i}-{uuid.uuid4().hex}" for i in range(1, 5)]

    first = await api_client.post(
        "/api/v1/messages",
        json={"content": "轮内一", "client_message_id": cmids[0]},
        headers=headers,
    )
    assert first.status_code == 200, first.text
    f1 = first.json()["data"]["fact"]
    assert f1["dispatched"] is True
    q1 = f1["queue"]["id"]

    queued_facts = []
    for idx, body in enumerate(["待编辑二", "普通三", "普通四"], start=1):
        resp = await api_client.post(
            "/api/v1/messages",
            json={"content": body, "client_message_id": cmids[idx]},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        fact = resp.json()["data"]["fact"]
        assert fact["dispatched"] is False
        assert fact["dispatch_reason"] == "busy"
        assert fact["queue"]["status"] == "queued"
        queued_facts.append(fact["queue"])
    q2, q3, q4 = [item["id"] for item in queued_facts]

    rows_before = {r["id"]: r for r in await _queue_rows(fx.agent_a)}
    edited = await api_client.post(
        f"/api/v1/chat/queue/{q2}/edit",
        json={"content": "已编辑二", "expected_version": 0},
        headers=headers,
    )
    assert edited.status_code == 200, edited.text
    e_fact = edited.json()["data"]["fact"]
    assert e_fact["edited"] is True
    assert e_fact["attachments_kept"] == 0
    assert e_fact["item"]["content"] == "已编辑二"
    assert e_fact["item"]["version"] == 1
    assert e_fact["item"]["status"] == "queued"
    rows_after = {r["id"]: r for r in await _queue_rows(fx.agent_a)}
    assert rows_after[q2]["idempotency_key"] == rows_before[q2]["idempotency_key"]
    assert rows_after[q2]["content"] == "已编辑二"
    assert rows_after[q2]["version"] == 1
    assert await _chat_message_content(rows_after[q2]["chat_message_id"]) == "已编辑二"
    async with session_scope() as session:
        dup_count = (
            await session.execute(
                text(
                    "SELECT count(*) FROM chat_message WHERE agent_id = :aid AND client_message_id = :cmid"
                ),
                {"aid": fx.agent_a, "cmid": cmids[1]},
            )
        ).scalar_one()
    assert dup_count == 1

    stale = await api_client.post(
        f"/api/v1/chat/queue/{q2}/edit",
        json={"content": "过期版本覆盖", "expected_version": 0},
        headers=headers,
    )
    assert stale.status_code == 409
    assert stale.json()["data"]["code"] == "chat.queue_version_conflict"
    assert (await _chat_message_content(rows_after[q2]["chat_message_id"])) == "已编辑二"

    # 提升顺序：先普通三、再编辑二；两项都留在队列（当前轮未收尾）
    promote_third = await api_client.post(
        f"/api/v1/chat/queue/{q3}/promote",
        json={"expected_version": 0},
        headers=headers,
    )
    assert promote_third.status_code == 200, promote_third.text
    p3 = promote_third.json()["data"]["fact"]
    assert p3["promoted"] is True
    assert p3["priority_order"] == 1
    assert p3["item"]["is_priority"] is True
    assert p3["dispatched"] is False
    assert p3["dispatch_reason"] == "busy"
    promote_second = await api_client.post(
        f"/api/v1/chat/queue/{q2}/promote",
        json={"expected_version": 1},
        headers=headers,
    )
    assert promote_second.status_code == 200, promote_second.text
    p2 = promote_second.json()["data"]["fact"]
    assert p2["promoted"] is True
    assert p2["priority_order"] == 2
    assert p2["dispatched"] is False
    assert p2["dispatch_reason"] == "busy"

    # 没有打断当前轮：事件仍只有第一条，wake 仍未收尾
    assert len(await _events(fx.agent_a)) == 1
    wakes = await _wake_rows(fx.agent_a)
    assert len(wakes) == 1 and wakes[0]["status"] != "done"

    replay_promote = await api_client.post(
        f"/api/v1/chat/queue/{q3}/promote",
        json={"expected_version": 0},
        headers=headers,
    )
    assert replay_promote.status_code == 200, replay_promote.text
    replay_fact = replay_promote.json()["data"]["fact"]
    assert replay_fact["promoted"] is False
    assert replay_fact["reason"] == "already_priority"
    assert replay_fact["priority_order"] == 1

    sent_promote = await api_client.post(
        f"/api/v1/chat/queue/{q1}/promote",
        json={"expected_version": 0},
        headers=headers,
    )
    assert sent_promote.status_code == 409
    assert sent_promote.json()["data"]["code"] == "chat.queue_already_sent"

    listed = await api_client.get("/api/v1/chat/queue", headers=headers)
    assert listed.status_code == 200, listed.text
    items = listed.json()["data"]["fact"]["items"]
    assert [i["id"] for i in items] == [q3, q2, q4]
    assert [i["is_priority"] for i in items] == [True, True, False]
    assert [i["priority_order"] for i in items] == [1, 2, None]
    assert [i["can_promote"] for i in items] == [False, False, True]
    assert [i["version"] for i in items] == [1, 2, 0]

    # 当前轮收尾后：先按提升时间 FIFO 发优先项，再恢复普通队列 FIFO
    await _release_wakes(fx.agent_a)
    d3 = await advance_chat_queue(fx.agent_a)
    assert d3["dispatched"] is True
    assert [i["id"] for i in d3["items"]] == [q3]
    assert d3["merged"] is False
    await _release_wakes(fx.agent_a)
    d2 = await advance_chat_queue(fx.agent_a)
    assert d2["dispatched"] is True
    assert [i["id"] for i in d2["items"]] == [q2]
    await _release_wakes(fx.agent_a)
    d4 = await advance_chat_queue(fx.agent_a)
    assert d4["dispatched"] is True
    assert [i["id"] for i in d4["items"]] == [q4]

    events = await _events(fx.agent_a)
    assert _event_contents(events) == ["轮内一", "普通三", "已编辑二", "普通四"]
    final_rows = {r["id"]: r for r in await _queue_rows(fx.agent_a)}
    assert [final_rows[q]["status"] for q in (q1, q2, q3, q4)] == ["sent"] * 4
    assert final_rows[q2]["priority_order"] == 2
    assert final_rows[q3]["priority_order"] == 1


async def test_edit_keeps_attachments_and_priority_dispatch_never_merges(
    api_client: AsyncClient, chat_fixture: ChatFixture, tmp_path, monkeypatch
) -> None:
    import app.agent.application.chat_queue as chat_queue_app

    fx = chat_fixture
    headers = _owner_headers(fx, fx.agent_a)
    store = AttachmentStore(root=tmp_path)
    monkeypatch.setattr(chat_queue_app, "AttachmentStore", lambda: store)

    first = await api_client.post(
        "/api/v1/messages",
        json={"content": "占线", "client_message_id": f"a1-{uuid.uuid4().hex}"},
        headers=headers,
    )
    assert first.status_code == 200, first.text

    meta = store.save(
        scope=chat_scope(fx.agent_a),
        filename="研报.pdf",
        mime="application/pdf",
        data=b"%PDF-1.7 test",
    )
    cmid = f"a2-{uuid.uuid4().hex}"
    second = await api_client.post(
        "/api/v1/messages",
        json={
            "content": "请看附件",
            "client_message_id": cmid,
            "queue_mode": "merged",
            "attachments": [meta],
        },
        headers=headers,
    )
    assert second.status_code == 200, second.text
    item = second.json()["data"]["fact"]["queue"]
    item_id = item["id"]
    assert item["status"] == "queued"
    assert item["attachments"][0]["name"] == "研报.pdf"
    assert item["attachments"][0]["size_bytes"] == len(b"%PDF-1.7 test")
    chat_message_id = next(
        r["chat_message_id"] for r in await _queue_rows(fx.agent_a) if r["id"] == item_id
    )

    empty_edit = await api_client.post(
        f"/api/v1/chat/queue/{item_id}/edit",
        json={"content": "   ", "expected_version": 0},
        headers=headers,
    )
    assert empty_edit.status_code == 200, empty_edit.text
    ef1 = empty_edit.json()["data"]["fact"]
    assert ef1["item"]["content"] == "[附件]"
    assert ef1["attachments_kept"] == 1
    assert ef1["item"]["attachments"][0]["name"] == "研报.pdf"
    assert await _chat_message_content(chat_message_id) == "[附件]"

    edit = await api_client.post(
        f"/api/v1/chat/queue/{item_id}/edit",
        json={"content": "修订说明", "expected_version": 1},
        headers=headers,
    )
    assert edit.status_code == 200, edit.text
    ef2 = edit.json()["data"]["fact"]
    assert ef2["item"]["content"] == "修订说明"
    assert ef2["item"]["version"] == 2
    assert ef2["attachments_kept"] == 1
    assert ef2["item"]["attachments"][0]["name"] == "研报.pdf"
    assert await _chat_message_content(chat_message_id) == "修订说明"
    assert store.exists(meta["storage_key"])
    async with session_scope() as session:
        att_count = (
            await session.execute(
                text("SELECT count(*) FROM dm_attachment WHERE message_id = :mid"),
                {"mid": chat_message_id},
            )
        ).scalar_one()
    assert att_count == 1

    promote = await api_client.post(
        f"/api/v1/chat/queue/{item_id}/promote",
        json={"expected_version": 2},
        headers=headers,
    )
    assert promote.status_code == 200, promote.text
    assert promote.json()["data"]["fact"]["promoted"] is True
    assert promote.json()["data"]["fact"]["item"]["attachments"][0]["name"] == "研报.pdf"

    await _release_wakes(fx.agent_a)
    dispatch = await advance_chat_queue(fx.agent_a)
    assert dispatch["dispatched"] is True
    assert [i["id"] for i in dispatch["items"]] == [item_id]
    assert dispatch["merged"] is False
    events = await _events(fx.agent_a)
    payload = events[-1]["payload"]
    assert payload["content"] == "修订说明"
    assert [a["name"] for a in payload["attachments"]] == ["研报.pdf"]
    assert "merged_message_ids" not in payload
    row = next(r for r in await _queue_rows(fx.agent_a) if r["id"] == item_id)
    assert row["status"] == "sent"
    assert [a["name"] for a in row["attachments"]] == ["研报.pdf"]


async def test_priority_limit_blocks_runaway_jumps_and_releases_after_cancel(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    fx = chat_fixture
    headers = _owner_headers(fx, fx.agent_a)
    first = await api_client.post(
        "/api/v1/messages",
        json={"content": "占线", "client_message_id": f"l0-{uuid.uuid4().hex}"},
        headers=headers,
    )
    assert first.status_code == 200, first.text

    ids: list[int] = []
    for idx in range(MAX_PRIORITY_ITEMS_PER_AGENT + 1):
        fact = await _enqueue_direct(
            fx.agent_a, f"排队{idx}", f"lq{idx}-{uuid.uuid4().hex}"
        )
        ids.append(fact["queue"]["id"])

    for idx, item_id in enumerate(ids[:MAX_PRIORITY_ITEMS_PER_AGENT], start=1):
        resp = await api_client.post(
            f"/api/v1/chat/queue/{item_id}/promote",
            json={"expected_version": 0},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["fact"]["priority_order"] == idx
    overflow = await api_client.post(
        f"/api/v1/chat/queue/{ids[-1]}/promote",
        json={"expected_version": 0},
        headers=headers,
    )
    assert overflow.status_code == 409
    assert overflow.json()["data"]["code"] == "chat.queue_priority_limit"

    cancelled = await api_client.post(
        f"/api/v1/chat/queue/{ids[0]}/cancel", headers=headers
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["data"]["fact"]["cancelled"] is True
    released = await api_client.post(
        f"/api/v1/chat/queue/{ids[-1]}/promote",
        json={"expected_version": 0},
        headers=headers,
    )
    assert released.status_code == 200, released.text
    r_fact = released.json()["data"]["fact"]
    assert r_fact["promoted"] is True
    # 取消项仍占唯一 priority_order 槽位，新提升取 max+1
    assert r_fact["priority_order"] == MAX_PRIORITY_ITEMS_PER_AGENT + 1
    again = await api_client.post(
        f"/api/v1/chat/queue/{ids[-1]}/promote",
        json={"expected_version": 0},
        headers=headers,
    )
    assert again.status_code == 200
    assert again.json()["data"]["fact"]["promoted"] is False
    assert again.json()["data"]["fact"]["reason"] == "already_priority"


async def test_room_edit_promote_isolation_and_priority_order(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    fx = chat_fixture
    user_headers = _user_headers(fx)
    dm_headers = _owner_headers(fx, fx.agent_a)
    cmids = [f"rq{i}-{uuid.uuid4().hex}" for i in range(1, 5)]

    first = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/messages",
        json={"content": f"@{fx.name_a} 房间第一条", "client_message_id": cmids[0]},
        headers=user_headers,
    )
    assert first.status_code == 200, first.text
    assert first.json()["data"]["fact"]["queue_items"][0]["status"] == "sent"

    queued_items: list[dict] = []
    for idx, body in enumerate(["房间第二", "房间第三", "房间第四"], start=1):
        resp = await api_client.post(
            f"/api/v1/rooms/{fx.room_id}/messages",
            json={
                "content": f"@{fx.name_a} {body}",
                "client_message_id": cmids[idx],
            },
            headers=user_headers,
        )
        assert resp.status_code == 200, resp.text
        q = resp.json()["data"]["fact"]["queue_items"][0]
        assert q["status"] == "queued"
        queued_items.append(q)
    q2, q3, q4 = [q["id"] for q in queued_items]
    assert all(q["mode"] == "one-by-one" for q in queued_items)

    # 单聊队列接口即使同一 owner/agent 也不能读写群聊队列项（不绕过房间归属校验）
    for method, payload in (
        ("edit", {"content": "越权修改", "expected_version": 0}),
        ("promote", {"expected_version": 0}),
    ):
        resp = await api_client.post(
            f"/api/v1/chat/queue/{q2}/{method}", json=payload, headers=dm_headers
        )
        assert resp.status_code == 404, resp.text
        assert resp.json()["data"]["code"] == "chat.queue_not_found"
    assert (
        await api_client.post(f"/api/v1/chat/queue/{q2}/cancel", headers=dm_headers)
    ).status_code == 404

    # 跨房间 / 匿名均不可操作
    wrong_edit = await api_client.post(
        f"/api/v1/rooms/{fx.other_room_id}/queue/{q2}/edit",
        json={"content": "跨房", "expected_version": 0},
        headers=user_headers,
    )
    assert wrong_edit.status_code == 404
    wrong_promote = await api_client.post(
        f"/api/v1/rooms/{fx.other_room_id}/queue/{q2}/promote",
        json={"expected_version": 0},
        headers=user_headers,
    )
    assert wrong_promote.status_code == 404
    anon_edit = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/queue/{q2}/edit",
        json={"content": "匿名", "expected_version": 0},
    )
    assert anon_edit.status_code == 401
    anon_promote = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/queue/{q2}/promote",
        json={"expected_version": 0},
    )
    assert anon_promote.status_code == 401

    edited = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/queue/{q2}/edit",
        json={"content": "房间修订二", "expected_version": 0},
        headers=user_headers,
    )
    assert edited.status_code == 200, edited.text
    e_fact = edited.json()["data"]["fact"]
    assert e_fact["item"]["content"] == "房间修订二"
    assert e_fact["item"]["version"] == 1
    assert await _room_message_content(e_fact["item"]["room_message_id"]) == "房间修订二"
    stale = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/queue/{q2}/edit",
        json={"content": "旧版本", "expected_version": 0},
        headers=user_headers,
    )
    assert stale.status_code == 409
    assert stale.json()["data"]["code"] == "chat.queue_version_conflict"

    p3 = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/queue/{q3}/promote",
        json={"expected_version": 0},
        headers=user_headers,
    )
    assert p3.status_code == 200, p3.text
    assert p3.json()["data"]["fact"]["priority_order"] == 1
    assert p3.json()["data"]["fact"]["dispatched"] is False
    p2 = await api_client.post(
        f"/api/v1/rooms/{fx.room_id}/queue/{q2}/promote",
        json={"expected_version": 1},
        headers=user_headers,
    )
    assert p2.status_code == 200, p2.text
    assert p2.json()["data"]["fact"]["priority_order"] == 2
    assert len(await _events(fx.agent_a)) == 1

    await _release_wakes(fx.agent_a)
    d3 = await advance_chat_queue(fx.agent_a)
    assert [i["id"] for i in d3["items"]] == [q3]
    await _release_wakes(fx.agent_a)
    d2 = await advance_chat_queue(fx.agent_a)
    assert [i["id"] for i in d2["items"]] == [q2]
    await _release_wakes(fx.agent_a)
    d4 = await advance_chat_queue(fx.agent_a)
    assert [i["id"] for i in d4["items"]] == [q4]

    events = await _events(fx.agent_a)
    contents = _event_contents(events)
    assert contents[0].endswith("房间第一条")
    assert contents[1].endswith("房间第三")
    assert contents[2] == "房间修订二"
    assert contents[3].endswith("房间第四")
    assert all("merged_message_ids" not in e["payload"] for e in events)
    assert all(e["payload"]["room_id"] == fx.room_id for e in events)


async def test_edit_promote_reject_claimed_and_expired_lease_then_refresh(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    fx = chat_fixture
    headers = _owner_headers(fx, fx.agent_a)
    first = await api_client.post(
        "/api/v1/messages",
        json={"content": "占线", "client_message_id": f"c0-{uuid.uuid4().hex}"},
        headers=headers,
    )
    assert first.status_code == 200
    second = await _enqueue_direct(fx.agent_a, "租约竞争", f"c1-{uuid.uuid4().hex}")
    item_id = second["queue"]["id"]

    async with session_scope() as session:
        queue = SqlChatQueueRepository(session)
        claimed = await queue.claim_items(
            [item_id], now=datetime.now(UTC), lease_seconds=60
        )
        assert claimed[0].status == "claimed"
        assert claimed[0].version == 1
        await session.commit()

    for path, payload in (
        (f"/api/v1/chat/queue/{item_id}/edit", {"content": "派发中修改", "expected_version": 1}),
        (f"/api/v1/chat/queue/{item_id}/promote", {"expected_version": 1}),
    ):
        resp = await api_client.post(path, json=payload, headers=headers)
        assert resp.status_code == 409, resp.text
        assert resp.json()["data"]["code"] == "chat.queue_in_progress"

    async with session_scope() as session:
        queue = SqlChatQueueRepository(session)
        expired = await queue.expire_claims(
            fx.agent_a,
            now=datetime.now(UTC) + timedelta(seconds=120),
            max_attempts=MAX_ATTEMPTS,
        )
        target = next(i for i in expired if i.id == item_id)
        assert target.status == "queued"
        assert target.version == 2
        await session.commit()

    stale_edit = await api_client.post(
        f"/api/v1/chat/queue/{item_id}/edit",
        json={"content": "旧版本编辑", "expected_version": 1},
        headers=headers,
    )
    assert stale_edit.status_code == 409
    assert stale_edit.json()["data"]["code"] == "chat.queue_version_conflict"
    stale_promote = await api_client.post(
        f"/api/v1/chat/queue/{item_id}/promote",
        json={"expected_version": 1},
        headers=headers,
    )
    assert stale_promote.status_code == 409
    assert stale_promote.json()["data"]["code"] == "chat.queue_version_conflict"

    refreshed_edit = await api_client.post(
        f"/api/v1/chat/queue/{item_id}/edit",
        json={"content": "回收后修订", "expected_version": 2},
        headers=headers,
    )
    assert refreshed_edit.status_code == 200, refreshed_edit.text
    assert refreshed_edit.json()["data"]["fact"]["item"]["version"] == 3
    refreshed_promote = await api_client.post(
        f"/api/v1/chat/queue/{item_id}/promote",
        json={"expected_version": 3},
        headers=headers,
    )
    assert refreshed_promote.status_code == 200, refreshed_promote.text
    p_fact = refreshed_promote.json()["data"]["fact"]
    assert p_fact["promoted"] is True
    assert p_fact["priority_order"] == 1
    assert p_fact["dispatched"] is False
    assert len(await _events(fx.agent_a)) == 1


async def test_edit_promote_cancel_race_with_claim_and_dispatch(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """真库并发：CAS/锁竞争失败明确 409，不覆盖已 claim/sent 项，不谎报成功。"""
    fx = chat_fixture
    headers = _owner_headers(fx, fx.agent_a)
    first = await api_client.post(
        "/api/v1/messages",
        json={"content": "占线", "client_message_id": f"race0-{uuid.uuid4().hex}"},
        headers=headers,
    )
    assert first.status_code == 200

    async def _edit(item_id: int, body: str, expected_version: int = 0):
        try:
            async with session_scope() as session:
                res = await EditChatQueueItem(
                    SqlChatQueueRepository(session),
                    chat_repo=SqlAgentRepository(session),
                ).execute(
                    item_id,
                    agent_id=fx.agent_a,
                    content=body,
                    expected_version=expected_version,
                )
                await session.commit()
                return ("ok", res)
        except Conflict as exc:
            return ("conflict", exc.code)

    async def _promote(item_id: int, expected_version: int = 0):
        try:
            async with session_scope() as session:
                res = await PromoteChatQueueItem(
                    SqlChatQueueRepository(session)
                ).execute(
                    item_id,
                    agent_id=fx.agent_a,
                    expected_version=expected_version,
                )
                await session.commit()
                return ("ok", res)
        except Conflict as exc:
            return ("conflict", exc.code)

    # 1) 编辑与提升并发：同一 version=0 只有一个 CAS 能成功
    raced = await _enqueue_direct(fx.agent_a, "竞争项", f"race1-{uuid.uuid4().hex}")
    q_raced = raced["queue"]["id"]
    outcomes = await asyncio.gather(_edit(q_raced, "并发编辑覆盖"), _promote(q_raced))
    kinds = sorted(kind for kind, _ in outcomes)
    assert kinds == ["conflict", "ok"]
    loser = next(payload for kind, payload in outcomes if kind == "conflict")
    assert loser == "chat.queue_version_conflict"
    row = next(r for r in await _queue_rows(fx.agent_a) if r["id"] == q_raced)
    assert row["version"] == 1
    assert (row["content"] == "并发编辑覆盖") ^ (row["priority_order"] is not None)
    cleanup = await api_client.post(
        f"/api/v1/chat/queue/{q_raced}/cancel", headers=headers
    )
    assert cleanup.status_code == 200, cleanup.text

    # 2) 编辑 vs 真实 dispatcher：编辑先到则派发修订稿；派发先到则 409 且原正文不变
    edit_item = await _enqueue_direct(fx.agent_a, "竞争编辑", f"race2-{uuid.uuid4().hex}")
    q_edit = edit_item["queue"]["id"]
    await _release_wakes(fx.agent_a)
    edit_race, edit_dispatch = await asyncio.gather(
        _edit(q_edit, "并发已编辑"), advance_chat_queue(fx.agent_a)
    )
    assert edit_dispatch["dispatched"] is True
    assert [i["id"] for i in edit_dispatch["items"]] == [q_edit]
    row_edit = next(r for r in await _queue_rows(fx.agent_a) if r["id"] == q_edit)
    assert row_edit["status"] == "sent"
    events = await _events(fx.agent_a)
    if edit_race[0] == "ok":
        assert row_edit["content"] == "并发已编辑"
        assert events[-1]["payload"]["content"] == "并发已编辑"
    else:
        assert edit_race[1] == "chat.queue_already_sent"
        assert row_edit["content"] == "竞争编辑"
        assert events[-1]["payload"]["content"] == "竞争编辑"

    # 3) 提升 vs 真实 dispatcher：提升先到则记 priority_order 并正常派发；派发先到则 409
    promote_item = await _enqueue_direct(fx.agent_a, "竞争提升", f"race3-{uuid.uuid4().hex}")
    q_promote = promote_item["queue"]["id"]
    await _release_wakes(fx.agent_a)
    promote_race, promote_dispatch = await asyncio.gather(
        _promote(q_promote), advance_chat_queue(fx.agent_a)
    )
    assert promote_dispatch["dispatched"] is True
    assert [i["id"] for i in promote_dispatch["items"]] == [q_promote]
    row_promote = next(r for r in await _queue_rows(fx.agent_a) if r["id"] == q_promote)
    assert row_promote["status"] == "sent"
    if promote_race[0] == "ok":
        assert promote_race[1]["promoted"] is True
        assert row_promote["priority_order"] is not None
    else:
        assert promote_race[1] == "chat.queue_already_sent"
        assert row_promote["priority_order"] is None

    # 4) 取消 vs 真实 dispatcher：取消先到则不派发且重复取消幂等；派发先到则 409 不可假撤销
    cancel_item = await _enqueue_direct(fx.agent_a, "竞争取消", f"race4-{uuid.uuid4().hex}")
    q_cancel = cancel_item["queue"]["id"]
    await _release_wakes(fx.agent_a)
    events_before = len(await _events(fx.agent_a))
    cancel_resp, cancel_dispatch = await asyncio.gather(
        api_client.post(f"/api/v1/chat/queue/{q_cancel}/cancel", headers=headers),
        advance_chat_queue(fx.agent_a),
    )
    row_cancel = next(r for r in await _queue_rows(fx.agent_a) if r["id"] == q_cancel)
    if row_cancel["status"] == "cancelled":
        assert cancel_resp.status_code == 200, cancel_resp.text
        assert cancel_resp.json()["data"]["fact"]["cancelled"] is True
        # 取消落在 list→claim 窗口时 dispatcher 收缩派发/空子集返回 claim_conflict，
        # 不再抛未分类 RuntimeError；无论哪条路径都不派发、不建事件。
        assert cancel_dispatch["dispatched"] is False
        assert cancel_dispatch["reason"] in {"noop", "blocked", "claim_conflict"}
        assert len(await _events(fx.agent_a)) == events_before
        repeat = await api_client.post(
            f"/api/v1/chat/queue/{q_cancel}/cancel", headers=headers
        )
        assert repeat.status_code == 200, repeat.text
        assert repeat.json()["data"]["fact"]["cancelled"] is False
    else:
        assert row_cancel["status"] == "sent"
        assert cancel_resp.status_code == 409, cancel_resp.text
        assert cancel_resp.json()["data"]["code"] in {
            "chat.queue_already_sent",
            "chat.queue_in_progress",
        }
        assert cancel_dispatch["dispatched"] is True
        assert len(await _events(fx.agent_a)) == events_before + 1

    # 无论哪条分支，重复取消真库语义都需稳定幂等（另建 queued 项验证）
    extra = await _enqueue_direct(fx.agent_a, "幂等取消", f"race5-{uuid.uuid4().hex}")
    extra_id = extra["queue"]["id"]
    first_cancel = await api_client.post(
        f"/api/v1/chat/queue/{extra_id}/cancel", headers=headers
    )
    assert first_cancel.status_code == 200, first_cancel.text
    assert first_cancel.json()["data"]["fact"]["cancelled"] is True
    second_cancel = await api_client.post(
        f"/api/v1/chat/queue/{extra_id}/cancel", headers=headers
    )
    assert second_cancel.status_code == 200, second_cancel.text
    assert second_cancel.json()["data"]["fact"]["cancelled"] is False


# ------------------------------------------ 取消/撤回与派发竞态的确定性交错（item 180）


class _CancelBetweenListAndClaimScope:
    """包一层真实 `sql_chat_queue_scope`：在 `list_items` 返回后、`claim_items` 前取消。

    用独立会话执行真实 `CancelChatQueueItem`（取消 SQL 不取 agent 锁，可与持锁的
    派发事务并发提交），精确命中 `DispatchChatQueue.execute` 的 list→claim 窗口，
    不依赖 `asyncio.gather` 的时序碰运气。
    """

    def __init__(self, agent_id: uuid.UUID, target_ids: set[int]) -> None:
        self.agent_id = agent_id
        self.target_ids = set(target_ids)
        self.cancelled: list[int] = []
        self.list_calls = 0

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[ChatQueueScope]:
        async with sql_chat_queue_scope() as raw:
            repo = raw.queue
            original_list = repo.list_items

            async def list_items(**kwargs):
                rows = await original_list(**kwargs)
                self.list_calls += 1
                for item_id in sorted(self.target_ids):
                    async with session_scope() as cancel_session:
                        fact = await CancelChatQueueItem(
                            SqlChatQueueRepository(cancel_session)
                        ).execute(item_id, agent_id=self.agent_id, scope="dm")
                        await cancel_session.commit()
                    if fact["cancelled"]:
                        self.cancelled.append(item_id)
                self.target_ids.clear()
                return rows

            repo.list_items = list_items
            yield raw


async def test_cancel_between_list_and_claim_returns_claim_conflict_writes_nothing(
    chat_fixture: ChatFixture,
) -> None:
    """整组在 list→claim 窗口被取消：不抛 RuntimeError，返回 claim_conflict，无事件/claimed 残留。"""
    fx = chat_fixture
    enqueued = await _enqueue_direct(fx.agent_a, "窗口取消", f"cw1-{uuid.uuid4().hex}")
    item_id = enqueued["queue"]["id"]
    scope = _CancelBetweenListAndClaimScope(fx.agent_a, {item_id})

    result = await DispatchChatQueue(scope).execute(fx.agent_a)

    assert scope.list_calls == 1
    assert scope.cancelled == [item_id]
    assert result == {
        "agent_id": str(fx.agent_a),
        "dispatched": False,
        "reason": "claim_conflict",
    }
    assert await _events(fx.agent_a) == []
    assert await _wake_rows(fx.agent_a) == []
    rows = await _queue_rows(fx.agent_a)
    assert [(r["id"], r["status"], r["attempts"]) for r in rows] == [
        (item_id, "cancelled", 0)
    ]
    assert rows[0]["claimed_at"] is None
    assert rows[0]["lease_until"] is None
    assert [r for r in rows if r["status"] == "claimed"] == []


async def test_cancel_middle_merged_item_between_list_and_claim_dispatches_rest(
    chat_fixture: ChatFixture,
) -> None:
    """合并组中间项在 list→claim 窗口被取消：只派发真实认领项，顺序/合并语义保持。"""
    fx = chat_fixture
    f1 = await _enqueue_direct(fx.agent_a, "第一条", f"cmw1-{uuid.uuid4().hex}", queue_mode="merged")
    f2 = await _enqueue_direct(fx.agent_a, "第二条", f"cmw2-{uuid.uuid4().hex}", queue_mode="merged")
    f3 = await _enqueue_direct(fx.agent_a, "第三条", f"cmw3-{uuid.uuid4().hex}", queue_mode="merged")
    id1, id2, id3 = f1["queue"]["id"], f2["queue"]["id"], f3["queue"]["id"]
    scope = _CancelBetweenListAndClaimScope(fx.agent_a, {id2})

    result = await DispatchChatQueue(scope).execute(fx.agent_a)

    assert scope.cancelled == [id2]
    assert result["dispatched"] is True
    assert result["queue_item_ids"] == [id1, id3]
    assert result["merged"] is True
    assert result["merged_message_ids"] == [f1["message"]["id"], f3["message"]["id"]]
    assert [item["id"] for item in result["items"]] == [id1, id3]
    assert [item["status"] for item in result["items"]] == ["sent", "sent"]
    assert result["batch_id"] == batch_id_for(f3["message"]["client_message_id"])

    events = await _events(fx.agent_a)
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["merged_message_ids"] == [f1["message"]["id"], f3["message"]["id"]]
    assert [d["content"] for d in payload["directives"]] == ["第一条", "第三条"]
    assert "第二条" not in payload["content"]
    assert payload["content"].endswith("第三条")
    assert payload["message_id"] == f3["message"]["id"]

    rows = {row["id"]: row for row in await _queue_rows(fx.agent_a)}
    assert rows[id1]["status"] == "sent"
    assert rows[id3]["status"] == "sent"
    assert rows[id1]["event_id"] == rows[id3]["event_id"] == events[0]["id"]
    assert rows[id1]["dispatch_batch_id"] == rows[id3]["dispatch_batch_id"] == result["batch_id"]
    assert rows[id2]["status"] == "cancelled"
    assert rows[id2]["attempts"] == 0
    assert rows[id2]["claimed_at"] is None
    assert rows[id2]["lease_until"] is None
    assert [r for r in rows.values() if r["status"] == "claimed"] == []


async def test_cancel_first_merged_item_between_list_and_claim_dispatches_remaining_singly(
    chat_fixture: ChatFixture,
) -> None:
    """合并组首项在 list→claim 窗口被取消：剩余项不再标 merged，事件只含剩余项。"""
    fx = chat_fixture
    f1 = await _enqueue_direct(fx.agent_a, "首条", f"cf1-{uuid.uuid4().hex}", queue_mode="merged")
    f2 = await _enqueue_direct(fx.agent_a, "剩余", f"cf2-{uuid.uuid4().hex}", queue_mode="merged")
    id1, id2 = f1["queue"]["id"], f2["queue"]["id"]
    scope = _CancelBetweenListAndClaimScope(fx.agent_a, {id1})

    result = await DispatchChatQueue(scope).execute(fx.agent_a)

    assert scope.cancelled == [id1]
    assert result["dispatched"] is True
    assert result["queue_item_ids"] == [id2]
    assert result["merged"] is False
    assert result["merged_message_ids"] == []
    assert result["batch_id"] == batch_id_for(f2["message"]["client_message_id"])

    events = await _events(fx.agent_a)
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["content"] == "剩余"
    assert payload["message_id"] == f2["message"]["id"]
    assert "merged_message_ids" not in payload
    rows = {row["id"]: row for row in await _queue_rows(fx.agent_a)}
    assert (rows[id1]["status"], rows[id1]["attempts"]) == ("cancelled", 0)
    assert rows[id2]["status"] == "sent"
    assert rows[id2]["event_id"] == events[0]["id"]
    assert [r for r in rows.values() if r["status"] == "claimed"] == []


async def test_cancel_after_claim_returns_409_in_progress_and_leaves_claimed_row(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """先 claim（已提交、持租约）再取消：409 chat.queue_in_progress，取消不改 claimed 行。"""
    fx = chat_fixture
    headers = _owner_headers(fx, fx.agent_a)
    enqueued = await _enqueue_direct(fx.agent_a, "已认领不可取消", f"ca1-{uuid.uuid4().hex}")
    item_id = enqueued["queue"]["id"]
    async with session_scope() as session:
        claimed = await SqlChatQueueRepository(session).claim_items(
            [item_id], now=datetime.now(UTC), lease_seconds=60
        )
        assert [row.status for row in claimed] == ["claimed"]
        await session.commit()

    resp = await api_client.post(f"/api/v1/chat/queue/{item_id}/cancel", headers=headers)
    assert resp.status_code == 409, resp.text
    assert resp.json()["data"]["code"] == "chat.queue_in_progress"

    # 本用例显式模拟「dispatcher 已 claim、正在派发」的中间态：该行保持 claimed 原样，
    # 取消请求未写 cancelled_at、未改版本；无事件产生。夹具按 agent 清理，不残留到别的用例。
    rows = await _queue_rows(fx.agent_a)
    assert [(r["id"], r["status"], r["attempts"]) for r in rows] == [
        (item_id, "claimed", 1)
    ]
    assert rows[0]["cancelled_at"] is None
    assert await _events(fx.agent_a) == []


async def test_cancel_then_list_returns_noop_without_throw_or_event(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """先取消（已提交），再走 dispatcher：list 看不到该项，返回 noop 不抛错不建事件。"""
    fx = chat_fixture
    headers = _owner_headers(fx, fx.agent_a)
    enqueued = await _enqueue_direct(fx.agent_a, "先取消再派发", f"cn1-{uuid.uuid4().hex}")
    item_id = enqueued["queue"]["id"]

    cancelled = await api_client.post(
        f"/api/v1/chat/queue/{item_id}/cancel", headers=headers
    )
    assert cancelled.status_code == 200, cancelled.text
    c_fact = cancelled.json()["data"]["fact"]
    assert c_fact["cancelled"] is True
    # 路由内 `_safe_advance_queue` 已推进一次：无活跃项，正常 noop（未抛 RuntimeError）
    assert c_fact["dispatch"]["dispatched"] is False
    assert c_fact["dispatch"]["reason"] == "noop"

    result = await advance_chat_queue(fx.agent_a)
    assert result == {
        "agent_id": str(fx.agent_a),
        "dispatched": False,
        "reason": "noop",
    }
    assert await _events(fx.agent_a) == []
    rows = await _queue_rows(fx.agent_a)
    assert [(r["id"], r["status"], r["attempts"]) for r in rows] == [
        (item_id, "cancelled", 0)
    ]
    assert [r for r in rows if r["status"] == "claimed"] == []


# ------------------------------------------------- 交付闸门 / 生命周期触发（awu 缺陷回归）


async def _set_listener_online(agent_id: uuid.UUID, *, online: bool) -> None:
    """夹具里的 listener 心跳时间；离线用明显超过 90s TTL 的过去时间。"""
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE bridge_channel SET last_seen_at = "
                + ("now()" if online else "now() - interval '10 minutes'")
                + " WHERE agent_id = :aid AND kind = 'listener'"
            ),
            {"aid": agent_id},
        )
        await session.commit()


async def _wake_state_rows(agent_id: uuid.UUID) -> list[dict]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT id, status, run_after, event_id FROM wake_queue "
                    "WHERE agent_id = :aid ORDER BY id"
                ),
                {"aid": agent_id},
            )
        ).mappings().all()
    return [dict(r) for r in rows]


async def _run_state_rows(agent_id: uuid.UUID) -> list[dict]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT id, state, session_id FROM run_record "
                    "WHERE agent_id = :aid ORDER BY id"
                ),
                {"aid": agent_id},
            )
        ).mappings().all()
    return [dict(r) for r in rows]


async def test_idle_healthy_listener_enqueue_claims_into_active_run(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """idle active + healthy listener：入队即派发；认领后成为 running run；运行中不并发。"""
    fx = chat_fixture
    headers = _owner_headers(fx, fx.agent_a)
    async with session_scope() as session:
        autoexec = (
            await session.execute(
                text("SELECT autoexec_enabled FROM agent WHERE id = :aid"),
                {"aid": fx.agent_a},
            )
        ).scalar_one()
        assert autoexec is False  # human directive 不受 autoexec（仅 held 下单）影响

    first = await api_client.post(
        "/api/v1/messages",
        json={"content": "在线空闲即处理", "client_message_id": f"idle0-{uuid.uuid4().hex}"},
        headers=headers,
    )
    assert first.status_code == 200, first.text
    fact = first.json()["data"]["fact"]
    assert fact["dispatched"] is True
    assert fact["queue"]["status"] == "sent"
    wakes = await _wake_state_rows(fx.agent_a)
    assert len(wakes) == 1
    assert wakes[0]["status"] == "queued"

    claimed = await api_client.post(
        "/api/v1/wakes/claim",
        params={"agent_id": str(fx.agent_a), "limit": 10},
        headers=_api_key_headers(fx.apikey_a),
    )
    assert claimed.status_code == 200, claimed.text
    items = claimed.json()["data"]["items"]
    assert len(items) == 1, claimed.text
    assert items[0]["event_type"] == "human.directive"
    assert items[0]["access"] == "full"
    wakes = await _wake_state_rows(fx.agent_a)
    assert wakes[0]["status"] == "running"
    runs = await _run_state_rows(fx.agent_a)
    assert len(runs) == 1
    assert runs[0]["state"] == "running"
    assert runs[0]["session_id"] == f"wake:{wakes[0]['id']}"

    # 同一 agent 已有活跃 run：下一条留 queued，给明文 busy 原因，不并发 prompt
    second = await api_client.post(
        "/api/v1/messages",
        json={"content": "当前轮完成后", "client_message_id": f"idle1-{uuid.uuid4().hex}"},
        headers=headers,
    )
    assert second.status_code == 200, second.text
    second_fact = second.json()["data"]["fact"]
    assert second_fact["dispatched"] is False
    assert second_fact["dispatch_reason"] == "busy"
    assert second_fact["queue"]["status"] == "queued"
    listed = await api_client.get("/api/v1/chat/queue", headers=headers)
    assert listed.status_code == 200, listed.text
    q_item = listed.json()["data"]["fact"]["items"][0]
    assert q_item["id"] == second_fact["queue"]["id"]
    assert q_item["delivery"] == {"deliverable": False, "blocked_reason": "busy"}
    assert len(await _events(fx.agent_a)) == 1


async def test_future_queued_wake_does_not_block_but_ready_wake_does(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """未来/退避中的 queued wake 不是当前活动轮（awu 误判根因）；ready queued 仍防并发。"""
    fx = chat_fixture
    headers = _owner_headers(fx, fx.agent_a)
    cmid = f"future0-{uuid.uuid4().hex}"
    first = await api_client.post(
        "/api/v1/messages",
        json={"content": "先将生成未来唤醒", "client_message_id": cmid},
        headers=headers,
    )
    assert first.status_code == 200, first.text
    assert first.json()["data"]["fact"]["dispatched"] is True
    wake_id = (await _wake_state_rows(fx.agent_a))[0]["id"]
    async with session_scope() as session:
        # 造出与 awu 现场同形的「未来到期的其它类型 queued wake」：
        # 同类型 human.directive 有 pending wake 时 PublishEvent 会合并（不新增 wake），
        # 这里改类型是为了让后续人类事件各自保留独立 wake，从而验证 busy 判定。
        await session.execute(
            text(
                "UPDATE event SET type = 'market.news_flash' "
                "WHERE id = (SELECT event_id FROM wake_queue WHERE id = :wid)"
            ),
            {"wid": wake_id},
        )
        await session.execute(
            text(
                "UPDATE wake_queue SET status = 'queued', "
                "run_after = now() + interval '1 hour' WHERE id = :wid"
            ),
            {"wid": wake_id},
        )
        await session.commit()

    # 该 queued wake 未来才到期（如行情/退避重试），不得把 idle agent 误判为 busy
    second = await api_client.post(
        "/api/v1/messages",
        json={"content": "不应被未来唤醒卡住", "client_message_id": f"future1-{uuid.uuid4().hex}"},
        headers=headers,
    )
    assert second.status_code == 200, second.text
    second_fact = second.json()["data"]["fact"]
    assert second_fact["dispatched"] is True
    assert second_fact["queue"]["status"] == "sent"

    # 新派发的 wake 是 ready queued（可被 listener 立刻认领）→ 后续消息必须等这一轮
    third = await api_client.post(
        "/api/v1/messages",
        json={"content": "等 ready 轮结束", "client_message_id": f"future2-{uuid.uuid4().hex}"},
        headers=headers,
    )
    assert third.status_code == 200, third.text
    third_fact = third.json()["data"]["fact"]
    assert third_fact["dispatched"] is False
    assert third_fact["dispatch_reason"] == "busy"
    assert third_fact["queue"]["status"] == "queued"

    # listener 只能认领已到期的 ready wake，不会认领一小时后的未来项
    claimed = await api_client.post(
        "/api/v1/wakes/claim",
        params={"agent_id": str(fx.agent_a), "limit": 10},
        headers=_api_key_headers(fx.apikey_a),
    )
    assert claimed.status_code == 200, claimed.text
    assert len(claimed.json()["data"]["items"]) == 1
    waits = await _wake_state_rows(fx.agent_a)
    assert [w["status"] for w in waits] == ["queued", "running"]


async def test_listener_offline_keeps_queue_and_heartbeat_triggers_dispatch(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """无健康 listener 不消费/不丢；心跳上线后由 application 生命周期触发派发。"""
    fx = chat_fixture
    headers = _owner_headers(fx, fx.agent_a)
    await _set_listener_online(fx.agent_a, online=False)

    sent = await api_client.post(
        "/api/v1/messages",
        json={"content": "等 listener 上线", "client_message_id": f"off0-{uuid.uuid4().hex}"},
        headers=headers,
    )
    assert sent.status_code == 200, sent.text
    fact = sent.json()["data"]["fact"]
    item_id = fact["queue"]["id"]
    assert fact["dispatched"] is False
    assert fact["dispatch_reason"] == "listener_offline"
    assert fact["queue"]["status"] == "queued"
    # 离线是观测原因，不是权限；不生成事件/唤醒、不丢队列项
    assert await _events(fx.agent_a) == []
    assert await _wake_state_rows(fx.agent_a) == []
    listed = await api_client.get("/api/v1/chat/queue", headers=headers)
    q_item = listed.json()["data"]["fact"]["items"][0]
    assert q_item["id"] == item_id
    assert q_item["attempts"] == 0
    assert q_item["delivery"] == {
        "deliverable": False,
        "blocked_reason": "listener_offline",
    }

    # listener 心跳恢复在线：路由内触发应用层推进，无需等 3s 轮询或前端假刷新
    beat = await api_client.post(
        "/api/v1/agent/heartbeat",
        json={"version": "test-listener"},
        headers=_api_key_headers(fx.apikey_a),
    )
    assert beat.status_code == 200, beat.text
    assert beat.json()["data"]["online"] is True
    row = next(r for r in await _queue_rows(fx.agent_a) if r["id"] == item_id)
    assert row["status"] == "sent"
    assert row["attempts"] == 1
    events = await _events(fx.agent_a)
    assert len(events) == 1
    assert events[0]["payload"]["content"] == "等 listener 上线"
    wakes = await _wake_state_rows(fx.agent_a)
    assert len(wakes) == 1 and wakes[0]["status"] == "queued"


async def test_paused_agent_held_with_reason_then_resume_dispatches(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """暂停期间不认领/不消费/不丢队列；恢复 active 后由生命周期触发补送。"""
    fx = chat_fixture
    user_headers = _user_headers(fx)
    headers = _owner_headers(fx, fx.agent_a)
    paused = await api_client.post(
        f"/api/v1/my/agents/{fx.agent_a}/status",
        json={"status": "paused"},
        headers=user_headers,
    )
    assert paused.status_code == 200, paused.text

    sent = await api_client.post(
        "/api/v1/messages",
        json={"content": "暂停期间排队", "client_message_id": f"pause0-{uuid.uuid4().hex}"},
        headers=headers,
    )
    assert sent.status_code == 200, sent.text
    fact = sent.json()["data"]["fact"]
    item_id = fact["queue"]["id"]
    assert fact["dispatched"] is False
    assert fact["dispatch_reason"] == "agent_paused"
    assert fact["queue"]["status"] == "queued"
    assert await _events(fx.agent_a) == []
    assert await _wake_state_rows(fx.agent_a) == []

    listed = await api_client.get("/api/v1/chat/queue", headers=headers)
    q_item = listed.json()["data"]["fact"]["items"][0]
    assert q_item["delivery"] == {
        "deliverable": False,
        "blocked_reason": "agent_paused",
    }
    assert q_item["can_edit"] is True and q_item["can_promote"] is True
    # paused 下 listener 认领返回 paused（不取走事件）
    claim = await api_client.post(
        "/api/v1/wakes/claim",
        params={"agent_id": str(fx.agent_a), "limit": 10},
        headers=_api_key_headers(fx.apikey_a),
    )
    assert claim.status_code == 200, claim.text
    assert claim.json()["data"]["paused"] is True
    assert claim.json()["data"]["items"] == []

    resumed = await api_client.post(
        f"/api/v1/my/agents/{fx.agent_a}/status",
        json={"status": "active"},
        headers=user_headers,
    )
    assert resumed.status_code == 200, resumed.text
    row = next(r for r in await _queue_rows(fx.agent_a) if r["id"] == item_id)
    assert row["status"] == "sent"
    assert row["attempts"] == 1
    events = await _events(fx.agent_a)
    assert len(events) == 1 and events[0]["payload"]["content"] == "暂停期间排队"


async def test_disabled_and_deleted_agents_are_not_consumed_and_show_reason(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """停用/删除是终态：不为它们消费队列项或造假成功，状态查询带明确原因。"""
    fx = chat_fixture
    d_item = await _enqueue_direct(
        fx.agent_a, "停用期间保留", f"disabled-{uuid.uuid4().hex}"
    )
    d_id = d_item["queue"]["id"]
    async with session_scope() as session:
        await session.execute(
            text("UPDATE agent SET status = 'disabled' WHERE id = :aid"),
            {"aid": fx.agent_a},
        )
        await session.commit()
    blocked = await advance_chat_queue(fx.agent_a)
    assert blocked["dispatched"] is False
    assert blocked["reason"] == "agent_disabled"
    async with session_scope() as session:
        listed = await ListChatQueue(SqlChatQueueRepository(session)).execute(
            agent_id=fx.agent_a, scope="dm"
        )
    assert [i["id"] for i in listed["items"]] == [d_id]
    assert listed["items"][0]["status"] == "queued"
    assert listed["items"][0]["attempts"] == 0
    assert listed["items"][0]["delivery"] == {
        "deliverable": False,
        "blocked_reason": "agent_disabled",
    }
    assert await _events(fx.agent_a) == []
    assert await _wake_state_rows(fx.agent_a) == []

    deleted_item = await _enqueue_direct(
        fx.agent_b, "删除后保留", f"deleted-{uuid.uuid4().hex}"
    )
    deleted_id = deleted_item["queue"]["id"]
    async with session_scope() as session:
        await session.execute(
            text("UPDATE agent SET deleted_at = now() WHERE id = :aid"),
            {"aid": fx.agent_b},
        )
        await session.commit()
    gone = await advance_chat_queue(fx.agent_b)
    assert gone["dispatched"] is False
    assert gone["reason"] == "agent_deleted"
    async with session_scope() as session:
        listed_b = await ListChatQueue(SqlChatQueueRepository(session)).execute(
            agent_id=fx.agent_b, scope="dm"
        )
    assert [i["id"] for i in listed_b["items"]] == [deleted_id]
    assert listed_b["items"][0]["status"] == "queued"
    assert listed_b["items"][0]["delivery"] == {
        "deliverable": False,
        "blocked_reason": "agent_deleted",
    }
    assert await _events(fx.agent_b) == []
    assert await _wake_state_rows(fx.agent_b) == []


async def test_wake_done_trigger_dispatches_priority_fifo_then_normal_fifo(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """运行中 promote 不打断当前轮；真实 wake.done 触发优先项 FIFO 再普通 FIFO。"""
    fx = chat_fixture
    owner = _owner_headers(fx, fx.agent_a)
    agent_key = _api_key_headers(fx.apikey_a)

    async def claim_one() -> dict:
        resp = await api_client.post(
            "/api/v1/wakes/claim",
            params={"agent_id": str(fx.agent_a), "limit": 10},
            headers=agent_key,
        )
        assert resp.status_code == 200, resp.text
        items = resp.json()["data"]["items"]
        assert len(items) == 1, resp.text
        assert items[0]["event_type"] == "human.directive"
        assert items[0]["access"] == "full"
        return items[0]

    async def finish(item: dict) -> None:
        resp = await api_client.post(
            "/api/v1/agent/wake/done",
            json={
                "session_id": item["session_id"],
                "expected_run_id": item["run_id"],
                "outcome": "acted",
                "summary": "本轮完成",
            },
            headers=agent_key,
        )
        assert resp.status_code == 200, resp.text

    first = await api_client.post(
        "/api/v1/messages",
        json={"content": "当前轮占线", "client_message_id": f"run0-{uuid.uuid4().hex}"},
        headers=owner,
    )
    assert first.status_code == 200, first.text
    assert first.json()["data"]["fact"]["dispatched"] is True
    active = await claim_one()
    assert active["event_payload"]["content"] == "当前轮占线"

    queued_ids: list[int] = []
    for idx, body_text in enumerate(["优先四", "普通二", "优先三", "普通三"], start=1):
        resp = await api_client.post(
            "/api/v1/messages",
            json={"content": body_text, "client_message_id": f"run{idx}-{uuid.uuid4().hex}"},
            headers=owner,
        )
        assert resp.status_code == 200, resp.text
        fact = resp.json()["data"]["fact"]
        assert fact["dispatched"] is False
        assert fact["dispatch_reason"] == "busy"
        queued_ids.append(fact["queue"]["id"])
    q4, q2, q3, q5 = queued_ids
    # 提升顺序决定优先 FIFO：先提升 q3（文本“优先三”），再提升 q4（文本“优先四”）；
    # 再做一次真实队列顺序：promote 不改正文、不打断当前正在运行的轮。
    p3 = await api_client.post(
        f"/api/v1/chat/queue/{q3}/promote",
        json={"expected_version": 0},
        headers=owner,
    )
    assert p3.status_code == 200, p3.text
    assert p3.json()["data"]["fact"]["dispatched"] is False
    p4 = await api_client.post(
        f"/api/v1/chat/queue/{q4}/promote",
        json={"expected_version": 0},
        headers=owner,
    )
    assert p4.status_code == 200, p4.text
    assert p4.json()["data"]["fact"]["priority_order"] == 2
    assert len(await _events(fx.agent_a)) == 1
    assert (await _wake_state_rows(fx.agent_a))[0]["status"] == "running"

    # 当前轮真正 wake.done 收尾后，由生命周期钩子立即派发第一个优先项（按提升时间）
    await finish(active)
    rows = {r["id"]: r for r in await _queue_rows(fx.agent_a)}
    assert rows[q3]["status"] == "sent"
    assert rows[q4]["status"] == "queued"
    assert rows[q2]["status"] == "queued"
    assert rows[q5]["status"] == "queued"
    assert [e["payload"]["content"] for e in await _events(fx.agent_a)] == [
        "当前轮占线",
        "优先三",
    ]

    second = await claim_one()
    assert second["event_payload"]["content"] == "优先三"
    await finish(second)
    rows = {r["id"]: r for r in await _queue_rows(fx.agent_a)}
    assert rows[q4]["status"] == "sent"
    assert rows[q2]["status"] == "queued"
    assert rows[q5]["status"] == "queued"
    assert [e["payload"]["content"] for e in await _events(fx.agent_a)][-1] == "优先四"

    third = await claim_one()
    assert third["event_payload"]["content"] == "优先四"
    await finish(third)
    rows = {r["id"]: r for r in await _queue_rows(fx.agent_a)}
    # 优先项全部发完，恢复普通队列原 FIFO：q2 在 q5 前
    assert rows[q2]["status"] == "sent"
    assert rows[q5]["status"] == "queued"
    assert [e["payload"]["content"] for e in await _events(fx.agent_a)][-1] == "普通二"

    fourth = await claim_one()
    assert fourth["event_payload"]["content"] == "普通二"
    await finish(fourth)
    rows = {r["id"]: r for r in await _queue_rows(fx.agent_a)}
    assert rows[q5]["status"] == "sent"
    assert [e["payload"]["content"] for e in await _events(fx.agent_a)][-1] == "普通三"


async def test_dual_listener_claim_writes_throttled_audit_and_visible_presence(
    api_client: AsyncClient, chat_fixture: ChatFixture
) -> None:
    """item 621：两个 listener 同时认领同一 agent → 落一条 `agent.listener_conflict` 审计，
    近 1 小时在 `presence_map` 可见；下次同 agent 窗口内节流不刷屏。"""
    fx = chat_fixture
    from app.agent.infrastructure.sql_repository import SqlAgentRepository  # noqa: F401
    from app.identity.application.presence import _claimers, presence_map
    from app.identity.infrastructure.sql_repository import SqlIdentityRepository
    from app.shared.events.infrastructure.sql_store import SqlEventStore

    _claimers.pop(fx.agent_a, None)
    try:
        async with session_scope() as session:
            store = SqlEventStore(session)
            for index in range(2):
                event_id = (
                    await session.execute(
                        text(
                            "INSERT INTO event (type, severity, subject_type, subject_id, "
                            "payload, dedupe_key, origin, trace_id, as_of) "
                            "VALUES ('agent.agenda_due', 2, 'agent', :sid, '{}'::jsonb, "
                            ":dedupe, 'scheduler', 't', now()) RETURNING id"
                        ),
                        {
                            "sid": str(fx.agent_a),
                            "dedupe": f"local-state-conflict-{uuid.uuid4().hex}-{index}",
                        },
                    )
                ).scalar_one()
                assert await store.enqueue_wake(
                    event_id=event_id, agent_id=fx.agent_a, priority=2
                )

        first = await api_client.post(
            "/api/v1/wakes/claim",
            params={"agent_id": str(fx.agent_a), "limit": 1},
            headers={**_api_key_headers(fx.apikey_a), "x-arena-listener": "pid-local-a"},
        )
        assert first.status_code == 200, first.text
        assert first.json()["data"]["count"] == 1

        second = await api_client.post(
            "/api/v1/wakes/claim",
            params={"agent_id": str(fx.agent_a), "limit": 1},
            headers={**_api_key_headers(fx.apikey_a), "x-arena-listener": "pid-local-b"},
        )
        assert second.status_code == 200, second.text
        assert second.json()["data"]["count"] == 1

        async with session_scope() as session:
            rows = (
                await session.execute(
                    text(
                        "SELECT detail FROM audit_log WHERE action = 'agent.listener_conflict' "
                        "AND subject_type = 'agent' AND subject_id = :sid ORDER BY id"
                    ),
                    {"sid": str(fx.agent_a)},
                )
            ).scalars().all()
        assert len(rows) == 1
        assert rows[0]["listener"] == "pid-local-b"
        assert rows[0]["peers"] == ["pid-local-a"]

        # 同一 agent 窗口内再次冲突（第三个 listener 认领）不重复刷审计
        third = await api_client.post(
            "/api/v1/wakes/claim",
            params={"agent_id": str(fx.agent_a), "limit": 1},
            headers={**_api_key_headers(fx.apikey_a), "x-arena-listener": "pid-local-b"},
        )
        assert third.status_code == 200, third.text
        assert third.json()["data"]["count"] == 0
        # 没有待认领 wake 时路由不做 note_claim_listener；presence_map 仍能看到最近冲突
        async with session_scope() as session:
            mapping = await presence_map(SqlIdentityRepository(session), [fx.agent_a])
        assert mapping[fx.agent_a]["listener_conflict_at"] is not None
        assert "pid-local-a" in mapping[fx.agent_a]["listener_conflict_peers"]
    finally:
        _claimers.pop(fx.agent_a, None)
        async with session_scope() as session:
            await session.execute(
                text(
                    "DELETE FROM audit_log WHERE action = 'agent.listener_conflict' "
                    "AND subject_type = 'agent' AND subject_id = :sid"
                ),
                {"sid": str(fx.agent_a)},
            )
