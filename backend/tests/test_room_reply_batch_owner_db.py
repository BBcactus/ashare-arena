"""房间回复 batch_id 归属（审计 P2-4）：跨 agent 不可抢注去重槽位。

审计结论（`/tmp/audit-agent.md` P2-4）：`AppendRoomAgentReply` 的 dedupe key 只由
`batch_id` 构成，而 `batch_id` 内嵌的 agent UUID 被丢弃、不校验归属。任何房内成员
拿别人的 `batch_id` 抢先回灌即可占住 `room-agent:{batch_id}`，真正 agent 的回复到达
时被判 deduped 静默丢弃，且消息 sender 是抢注者。

契约（真库 + REST 回灌链路）：

1. agent A 提交 agent B 的 batch_id → 4xx（`room.batch_id_agent_mismatch`），不落消息；
2. B 随后用自己的 batch_id 合法回灌 → 落库、`deduped=False`、sender 是 B；
3. 去重键由服务端用 `(agent_id, batch_id)` 生成，B 的消息占的是 B 自己的槽位。

库不可用整个文件 skip（与其它真库用例同口径）。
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

from app.agent.application.rooms import room_batch_id
from app.agent.infrastructure.room_repository import SqlRoomRepository
from app.identity.api.deps import require_agent
from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"


class Env:
    def __init__(
        self,
        client: AsyncClient,
        room_id: int,
        agent_a: uuid.UUID,
        agent_b: uuid.UUID,
        holder: dict[str, Any],
    ) -> None:
        self.client = client
        self.room_id = room_id
        self.agent_a = agent_a
        self.agent_b = agent_b
        self.holder = holder

    async def reply(self, *, content: str, batch_id: str) -> Any:
        return await self.client.post(
            f"/api/v1/agent/rooms/{self.room_id}/messages",
            json={"content": content, "batch_id": batch_id},
        )


async def _cleanup_room(room_id: int) -> None:
    async with session_scope() as session:
        await session.execute(
            text(
                "delete from wake_queue where event_id in "
                "(select id from event where payload->>'room_id' = :rid)"
            ),
            {"rid": str(room_id)},
        )
        await session.execute(
            text("delete from event where payload->>'room_id' = :rid"),
            {"rid": str(room_id)},
        )
        await session.execute(
            text("delete from chat_room_message where room_id = :rid"), {"rid": room_id}
        )
        await session.execute(
            text("delete from chat_room_member where room_id = :rid"), {"rid": room_id}
        )
        await session.execute(
            text("delete from chat_room where id = :rid"), {"rid": room_id}
        )


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def env() -> AsyncIterator[Env]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1 from chat_room_message limit 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库/没迁移都只表示本机跑不了真库用例
        pytest.skip(f"房间回灌归属用例需要 Postgres + alembic head：{exc}")

    from app.main import app

    agent_a, agent_b = uuid.uuid4(), uuid.uuid4()
    async with session_scope() as session:
        room = await SqlRoomRepository(session).create_room(
            owner_user_id=uuid.uuid4(),
            name=f"batch-owner-{uuid.uuid4().hex[:8]}",
            agent_ids=[agent_a, agent_b],
        )
        room_id = room.id

    holder: dict[str, Any] = {"agent_id": agent_a}
    app.dependency_overrides[require_agent] = lambda: SimpleNamespace(
        agent=SimpleNamespace(id=holder["agent_id"]),
        principal=SimpleNamespace(id=1),
        api_key_id=1,
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield Env(client, room_id, agent_a, agent_b, holder)
    finally:
        app.dependency_overrides.pop(require_agent, None)
        await _cleanup_room(room_id)


async def _message_rows(room_id: int, batch_id: str) -> list[Any]:
    async with session_scope() as session:
        return (
            await session.execute(
                text(
                    "select sender_type, sender_id, meta->>'dedupe_key' "
                    "from chat_room_message "
                    "where room_id = :rid and meta->>'batch_id' = :batch"
                ),
                {"rid": room_id, "batch": batch_id},
            )
        ).all()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_agent_cannot_squat_another_agents_reply_batch(env: Env) -> None:
    """A 抢注 B 的 batch → 4xx 拒绝；B 合法回灌 → 落库、deduped=False。"""
    batch_for_b = room_batch_id(env.room_id, env.agent_b, "c1")

    # 1) A 拿 B 的 batch 抢先回灌：必须被拒，且不落任何消息。
    env.holder["agent_id"] = env.agent_a
    stolen = await env.reply(content="替 B 抢答", batch_id=batch_for_b)
    body = stolen.json()
    assert stolen.status_code == 403, f"A 抢注 B 的 batch 未被拒绝：{body}"
    assert body["data"]["code"] == "room.batch_id_agent_mismatch", body
    assert await _message_rows(env.room_id, batch_for_b) == [], (
        "被拒绝的抢注不允许落消息（否则真 agent 的槽位已被占）"
    )

    # 2) B 随后合法回灌自己的 batch：必须落库且不是 deduped。
    env.holder["agent_id"] = env.agent_b
    legit = await env.reply(content="B 的合法回复", batch_id=batch_for_b)
    assert legit.status_code == 200, legit.json()
    fact = legit.json()["data"]["fact"]
    assert fact["deduped"] is False, "B 的合法回复被抢注者的去重键静默丢弃了"
    assert fact["message"]["batch_id"] == batch_for_b
    assert str(fact["message"]["sender_id"]) == str(env.agent_b)

    rows = await _message_rows(env.room_id, batch_for_b)
    assert len(rows) == 1, f"应恰好一条 B 的回复：{rows}"
    sender_type, sender_id, dedupe_key = rows[0]
    assert sender_type == "agent"
    assert str(sender_id) == str(env.agent_b)
    # 去重键由服务端按 (agent_id, batch_id) 生成：跨 agent 天然不同槽位。
    assert dedupe_key == f"room-agent:{env.agent_b}:{batch_for_b}"


async def _message_count(room_id: int) -> int:
    async with session_scope() as session:
        return int(
            await session.scalar(
                text("select count(*) from chat_room_message where room_id = :rid"),
                {"rid": room_id},
            )
        )


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_batch_id_variants_are_idempotent(env: Env) -> None:
    """F4：同一轮 batch 的合法变体（UUID 大小写 / 前后空白）命中去重，只落一条。"""
    batch = room_batch_id(env.room_id, env.agent_a, "c-f4")
    env.holder["agent_id"] = env.agent_a

    first = await env.reply(content="第一次回复", batch_id=batch)
    assert first.status_code == 200, first.json()
    first_fact = first.json()["data"]["fact"]
    assert first_fact["deduped"] is False
    message_id = first_fact["message"]["id"]

    variants = (
        f"room{env.room_id}-c-f4-{str(env.agent_a).upper()}",  # UUID 大写
        f"  {batch}  ",  # 前后空白
    )
    for variant in variants:
        response = await env.reply(content="变体重试", batch_id=variant)
        assert response.status_code == 200, response.json()
        fact = response.json()["data"]["fact"]
        assert fact["deduped"] is True, f"同轮 batch 的变体未被去重：{variant!r}"
        assert fact["message"]["id"] == message_id
    assert await _message_count(env.room_id) == 1, "变体重试重复落库"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_non_room_batch_heads_do_not_error(env: Env) -> None:
    """F3：上标 / 全角 / 超长「数字」房号按非法 batch 处理，不能 int() 崩成 500。"""
    env.holder["agent_id"] = env.agent_a
    batches = (
        f"room²-c1-{env.agent_a}",  # 上标 2：isdigit() 为真，int() 抛 ValueError
        f"room１２３-c1-{env.agent_a}",  # 全角数字：int() 会接受，不能当房号
        f"room{'9' * 30}-c1-{env.agent_a}",  # 超长数字头：超出 bigint 范围
    )
    for index, batch_id in enumerate(batches):
        response = await env.reply(content=f"非法 batch {index}", batch_id=batch_id)
        assert response.status_code == 200, (batch_id, response.json())
        fact = response.json()["data"]["fact"]
        assert fact["deduped"] is False
    assert await _message_count(env.room_id) == len(batches)
