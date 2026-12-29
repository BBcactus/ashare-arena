"""房间消息去重并发（审计 P1-1）：`(room_id, meta.dedupe_key)` 只允许一条。

应用层 check-then-insert 在并发下挡不住重复落库（审计实测 20 并发 → 19 条重复），
而且每条插入都会再发 mention/message 事件 → 重复唤醒。修复两层：

1. 部分唯一索引 `ux_chat_room_message_dedupe`（迁移 `20261284_room_message_dedupe`）——
   数据库是最终裁判；
2. `SqlRoomRepository.append_message` 撞索引时（SAVEPOINT 回滚后）回查已有消息，
   按幂等返回并标记 `deduped=True`；用例层据此跳过事件 / touch_room / 附件等副作用。

真库用例（`session_scope` + 真并发任务），库不可用整个文件 skip：

- 仓库层：20 并发同 key → 恰好 1 行、所有调用拿到同一个 message id；
- 用例层：并发 `SendRoomMessage`（同 `client_message_id`）/ `AppendRoomAgentReply`
  （同 `batch_id`）→ 各 1 条消息、各 1 个事件；
- 反证：临时 drop 唯一索引后并发重新产生重复行 —— 索引才是真正的防线。
"""
from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.agent.application.rooms import AppendRoomAgentReply, SendRoomMessage
from app.agent.domain.models import RoomSender
from app.agent.infrastructure.room_repository import SqlRoomRepository
from app.shared.events.application.publish import PublishEvent
from app.shared.events.infrastructure.directory import SqlDeliveryScope
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
INDEX_NAME = "ux_chat_room_message_dedupe"
CONCURRENCY = 20

#: 反证用例临时 drop 索引后的恢复语句（与迁移里的定义一致）
RECREATE_INDEX_SQL = (
    f"create unique index if not exists {INDEX_NAME} "
    "on chat_room_message (room_id, (meta ->> 'dedupe_key')) "
    "where meta ? 'dedupe_key'"
)


@pytest_asyncio.fixture(scope="session", loop_scope=LOOP_SCOPE, autouse=True)
async def _dedupe_index_guard() -> AsyncIterator[None]:
    """反证用例会临时 drop 全局唯一索引（审计复审 P3-4）：用例被 SIGKILL/中断
    打断时 finally 不执行，测试库可能留下「没有索引」的坏状态。会话开始先断言
    索引在（坏了直接 fail 提示环境问题，而不是让反证用例误绿），会话结束兜底
    建回 —— 即使某个用例异常退出，下一次会话也不会带着坏库跑。"""
    try:
        async with session_scope() as session:
            table = await session.scalar(text("select to_regclass('chat_room_message')"))
            index = await session.scalar(
                text("select to_regclass(:name)"), {"name": INDEX_NAME}
            )
    except Exception:  # noqa: BLE001 - 没库时各用例自己 skip，这里不拦
        yield
        return
    if table is not None and index is None:
        pytest.fail(
            f"测试库缺少 {INDEX_NAME}（上次反证用例被强杀留下的？）："
            "先 `alembic upgrade head` 或手工重建索引再跑"
        )
    yield
    # 收尾尽力而为（库已断开时不必再抛），不掩盖主用例结果
    with contextlib.suppress(Exception):
        async with session_scope() as session:
            await session.execute(text(RECREATE_INDEX_SQL))


async def _require_db() -> None:
    """连不上库 / 没迁移就整文件 skip（与其它真库用例同口径）。"""
    try:
        async with session_scope() as session:
            await session.execute(text("select 1 from chat_room_message limit 1"))
    except Exception as exc:  # noqa: BLE001 - 本机没库只表示跑不了真库用例
        pytest.skip(f"房间去重并发用例需要 Postgres + alembic head：{exc}")


async def _make_room(agent_ids: list[uuid.UUID]) -> tuple[int, uuid.UUID]:
    owner = uuid.uuid4()
    async with session_scope() as session:
        room = await SqlRoomRepository(session).create_room(
            owner_user_id=owner,
            name=f"race-{uuid.uuid4().hex[:8]}",
            agent_ids=agent_ids,
        )
    return room.id, owner


async def _cleanup_room(room_id: int) -> None:
    async with session_scope() as session:
        await session.execute(
            text("delete from chat_room_message where room_id = :rid"), {"rid": room_id}
        )
        await session.execute(
            text("delete from chat_room_member where room_id = :rid"), {"rid": room_id}
        )
        await session.execute(
            text("delete from chat_room where id = :rid"), {"rid": room_id}
        )


async def _append_once(
    *, room_id: int, sender_id: uuid.UUID, dedupe_key: str, content: str
) -> int:
    """独立 session 追加一条消息（真实并发路径：各自事务、各自连接）。"""
    async with session_scope() as session:
        message = await SqlRoomRepository(session).append_message(
            room_id=room_id,
            sender=RoomSender.USER,
            sender_id=sender_id,
            content=content,
            dedupe_key=dedupe_key,
        )
        return message.id


async def _rows_with_key(room_id: int, dedupe_key: str) -> list[int]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "select id from chat_room_message "
                    "where room_id = :rid and meta->>'dedupe_key' = :key"
                ),
                {"rid": room_id, "key": dedupe_key},
            )
        ).scalars().all()
    return [int(item) for item in rows]


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def db_ready() -> AsyncIterator[None]:
    await _require_db()
    yield


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_concurrent_append_same_dedupe_key_inserts_one_row(db_ready: None) -> None:
    """20 并发同 `(room_id, dedupe_key)` → 恰好 1 行，所有调用返回同一 message id。"""
    agent = uuid.uuid4()
    room_id, owner = await _make_room([agent])
    dedupe_key = f"race:{uuid.uuid4().hex}"
    try:
        ids = await asyncio.gather(
            *(
                _append_once(
                    room_id=room_id,
                    sender_id=owner,
                    dedupe_key=dedupe_key,
                    content=f"并发消息 {i}",
                )
                for i in range(CONCURRENCY)
            )
        )
        rows = await _rows_with_key(room_id, dedupe_key)
        assert len(rows) == 1, f"重复落库：{rows}"
        assert set(ids) == set(rows), f"调用方拿到的 id 不一致：{ids}"
    finally:
        await _cleanup_room(room_id)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_concurrent_send_room_message_same_client_message_id(
    db_ready: None,
) -> None:
    """并发 `SendRoomMessage` 同 `client_message_id` → 1 条消息、1 个唤醒事件。"""
    agent = uuid.uuid4()
    room_id, owner = await _make_room([agent])
    client_message_id = f"cmid-{uuid.uuid4().hex}"
    names = {agent: "小甲"}

    async def send_once() -> dict:
        async with session_scope() as session:
            return await SendRoomMessage(
                SqlRoomRepository(session), PublishEvent(SqlEventStore(session))
            ).execute(
                room_id=room_id,
                owner_user_id=owner,
                user_id=owner,
                content="@小甲 看一下银行",
                client_message_id=client_message_id,
                agent_names=names,
            )

    try:
        facts = await asyncio.gather(*(send_once() for _ in range(CONCURRENCY)))
        dedupe_key = f"room-user:{client_message_id}"
        rows = await _rows_with_key(room_id, dedupe_key)
        assert len(rows) == 1, f"重复落库：{rows}"
        created = [fact for fact in facts if not fact["deduped"]]
        assert len(created) == 1, "并发下只允许一个调用「真正新建」"
        assert all(fact["message"]["id"] == rows[0] for fact in facts)
        # 每条插入都会发 mention/message 事件；重复插入 = 重复唤醒。事件只允许一条。
        async with session_scope() as session:
            event_count = await session.scalar(
                text(
                    "select count(*) from event "
                    "where type = 'human.directive' and payload->>'room_id' = :rid"
                ),
                {"rid": str(room_id)},
            )
        assert int(event_count) == 1, f"重复事件：{event_count}"
    finally:
        await _cleanup_room(room_id)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_concurrent_append_room_agent_reply_same_batch_id(db_ready: None) -> None:
    """并发 `AppendRoomAgentReply` 同 `batch_id` → 1 条消息、1 个 `room.message` 事件。"""
    agent = uuid.uuid4()
    room_id, _owner = await _make_room([agent])
    batch_id = f"room{room_id}-{uuid.uuid4().hex}-{agent}"

    async def reply_once() -> dict:
        async with session_scope() as session:
            return await AppendRoomAgentReply(
                SqlRoomRepository(session),
                PublishEvent(
                    SqlEventStore(session),
                    delivery_scope=SqlDeliveryScope(session),
                ),
            ).execute(
                room_id=room_id,
                agent_id=agent,
                content="收到，先看成交量",
                batch_id=batch_id,
            )

    try:
        facts = await asyncio.gather(*(reply_once() for _ in range(CONCURRENCY)))
        # 去重键带调用者身份（审计 P2-4）：`(agent_id, batch_id)` 才是完整槽位，
        # 跨 agent 不可抢注；同一 agent 同 batch 的并发仍必须只落一条。
        dedupe_key = f"room-agent:{agent}:{batch_id}"
        rows = await _rows_with_key(room_id, dedupe_key)
        assert len(rows) == 1, f"重复落库：{rows}"
        created = [fact for fact in facts if not fact["deduped"]]
        assert len(created) == 1, "并发下只允许一个调用「真正新建」"
        assert all(fact["message"]["id"] == rows[0] for fact in facts)
        async with session_scope() as session:
            event_count = await session.scalar(
                text("select count(*) from event where dedupe_key = :key"),
                {"key": f"room-message:{rows[0]}"},
            )
        assert int(event_count) == 1, f"重复事件：{event_count}"
    finally:
        await _cleanup_room(room_id)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_unique_index_is_the_real_defense(db_ready: None) -> None:
    """反证：临时 drop 唯一索引 → 同样的并发重新产生重复行。

    证明「应用层 check-then-insert」单独挡不住并发，索引不是冗余的。
    结束后清掉本房间的重复行并把索引建回去。
    """
    agent = uuid.uuid4()
    room_id, owner = await _make_room([agent])
    dedupe_key = f"race-noidx:{uuid.uuid4().hex}"
    async with session_scope() as session:
        exists = await session.scalar(
            text("select to_regclass(:name)"), {"name": INDEX_NAME}
        )
        assert exists is not None, (
            f"测试库缺少 {INDEX_NAME}，反证用例拒绝在坏环境上跑（先 alembic upgrade head）"
        )
        await session.execute(text(f"drop index if exists {INDEX_NAME}"))
    try:
        ids = await asyncio.gather(
            *(
                _append_once(
                    room_id=room_id,
                    sender_id=owner,
                    dedupe_key=dedupe_key,
                    content=f"无索引并发 {i}",
                )
                for i in range(CONCURRENCY)
            )
        )
        assert len(set(ids)) > 1, "没有唯一索引时并发仍然只落一条？应用层挡不住才对"
    finally:
        async with session_scope() as session:
            await session.execute(
                text("delete from chat_room_message where room_id = :rid"),
                {"rid": room_id},
            )
            await session.execute(text(RECREATE_INDEX_SQL))
        await _cleanup_room(room_id)
