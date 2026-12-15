"""发消息侧附件锁的真库并发用例（复评 P2-2）。

已有的附件用例全在内存 `FakeRepo` 上跑，`lock_upload_keys` 只是桩，删掉发消息侧的
`await lock_upload_keys(...)` 也不会红。这里用真库两事务把竞态钉住：

1. 「清理」先拿 `pg_advisory_xact_lock`（`lock_attachment_keys`），事务不提交；
2. 并发发消息带着同一附件的 key：**必须**阻塞在锁上（没拿锁就会直接成功）；
3. 清理删文件/引用行并提交释放锁；发消息继续执行，`exists()` 看不到文件 →
   `InvalidArgument`（HTTP 422「附件已过期」），不会写悬空引用。

删掉 `SendRoomMessage` 里的锁调用，步骤 2 的「未完成」断言会立刻失败（复评已实测
这种变异在旧用例集里是绿的）。库连不上整个文件 skip（与其它真库用例同口径）。
"""
from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import delete, text

from app.agent.application.attachments import AttachmentStore
from app.agent.application.rooms import SendRoomMessage
from app.agent.infrastructure.models import ChatRoomAttachment
from app.agent.infrastructure.room_repository import SqlRoomRepository
from app.shared.events.application.publish import PublishEvent
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.advisory import lock_attachment_keys
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import InvalidArgument

pytestmark = pytest.mark.asyncio(loop_scope="session")

PROBE_MESSAGE_ID = 999_999_002


async def _require_db() -> None:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1 from chat_room_attachment limit 1"))
    except Exception as exc:  # noqa: BLE001 - 本机没库只表示跑不了真库用例
        pytest.skip(f"附件锁并发用例需要 Postgres + alembic head：{exc}")


async def _make_room(agent_id: uuid.UUID) -> tuple[int, uuid.UUID]:
    owner = uuid.uuid4()
    async with session_scope() as session:
        room = await SqlRoomRepository(session).create_room(
            owner_user_id=owner,
            name=f"upload-lock-{uuid.uuid4().hex[:8]}",
            agent_ids=[agent_id],
        )
    return room.id, owner


async def _cleanup(room_id: int, storage_key: str) -> None:
    async with session_scope() as session:
        await session.execute(
            delete(ChatRoomAttachment).where(
                ChatRoomAttachment.storage_key == storage_key
            )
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


async def test_cleanup_wins_lock_send_gets_422(tmp_path) -> None:
    await _require_db()
    agent = uuid.uuid4()
    room_id, owner = await _make_room(agent)
    storage_key = f"{room_id}/{uuid.uuid4().hex}.png"
    store = AttachmentStore(root=tmp_path)
    target = tmp_path / storage_key
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\x89PNG-lock")

    async with session_scope() as session:
        session.add(
            ChatRoomAttachment(
                message_id=PROBE_MESSAGE_ID,
                kind="image",
                name="lock.png",
                size_bytes=9,
                mime="image/png",
                storage_key=storage_key,
            )
        )
        await session.commit()

    lock_acquired = asyncio.Event()
    release = asyncio.Event()

    async def cleanup_holder() -> None:
        """模拟孤儿清理：先取锁，删文件 + 引用行后提交（提交即释放事务锁）。"""
        async with session_scope() as session:
            await lock_attachment_keys(session, [storage_key])
            lock_acquired.set()
            await release.wait()
            await session.execute(
                delete(ChatRoomAttachment).where(
                    ChatRoomAttachment.storage_key == storage_key
                )
            )
            store.remove(storage_key)
            await session.commit()

    async def send_message() -> dict:
        async with session_scope() as session:
            return await SendRoomMessage(
                SqlRoomRepository(session),
                PublishEvent(SqlEventStore(session)),
                store=store,
            ).execute(
                room_id=room_id,
                owner_user_id=owner,
                user_id=owner,
                content="[附件] 锁竞态",
                attachments=[
                    {
                        "storage_key": storage_key,
                        "name": "lock.png",
                        "size_bytes": 9,
                        "mime": "image/png",
                    }
                ],
            )

    holder = asyncio.create_task(cleanup_holder())
    try:
        await asyncio.wait_for(lock_acquired.wait(), timeout=5)
        sender = asyncio.create_task(send_message())
        await asyncio.sleep(0.5)
        # 清理持有锁且尚未提交：发消息必须被挡住。没有 lock_upload_keys 时这里已经完成，
        # 会带着一个指向即将被删文件的引用提交成功（竞态复活）。
        assert not sender.done(), "发消息没有等待附件 advisory lock（锁被删了？）"
        release.set()
        await asyncio.wait_for(holder, timeout=5)
        with pytest.raises(InvalidArgument, match="附件已过期"):
            await asyncio.wait_for(sender, timeout=5)
        # 消息事务已回滚：没有留下任何引用
        async with session_scope() as session:
            refs = await session.scalar(
                text(
                    "select count(*) from chat_room_attachment where storage_key = :key"
                ),
                {"key": storage_key},
            )
        assert int(refs) == 0
        assert not target.exists()
    finally:
        release.set()
        for task in (holder,):
            task.cancel()
        await _cleanup(room_id, storage_key)
