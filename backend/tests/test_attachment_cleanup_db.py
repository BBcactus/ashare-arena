"""附件引用集合的真库契约：房间 + 单聊两张表是 union，漏掉任一都必须变红。

单测的 `FakeRepo` 只能证明用例逻辑，证明不了 SQL：这里真实插入
`chat_room_attachment` 与 `dm_attachment` 各一行，断言 `referenced_storage_keys()`
同时包含两个 key。把任意一侧的 SELECT 删掉（变异）对应用例就会失败。

用一次性/测试库跑；库连不上整个文件 skip（与其它真库用例同口径）。清理只删本用例
造的行，不碰共享库里的真实数据。
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import delete, text

from app.agent.infrastructure.attachment_cleanup_repository import (
    SqlAttachmentCleanupRepository,
)
from app.agent.infrastructure.models import ChatRoomAttachment, DmAttachment
from app.shared.infra.db import session_scope

pytestmark = pytest.mark.asyncio(loop_scope="session")

#: 避开真实消息 id（两张表都没有外键，但别撞已有行）。
PROBE_MESSAGE_ID = 999_999_001


async def test_referenced_storage_keys_unions_room_and_dm() -> None:
    room_key = f"7/{uuid.uuid4().hex}.png"
    dm_key = f"chat_{uuid.uuid4()}/{uuid.uuid4().hex}.png"

    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库就 skip（同 conftest 口径）
        pytest.skip(f"附件引用契约需要真库：{exc}")

    async with session_scope() as session:
        session.add(
            ChatRoomAttachment(
                message_id=PROBE_MESSAGE_ID,
                kind="image",
                name="room.png",
                size_bytes=3,
                mime="image/png",
                storage_key=room_key,
            )
        )
        session.add(
            DmAttachment(
                message_id=PROBE_MESSAGE_ID,
                kind="file",
                name="dm.pdf",
                size_bytes=3,
                mime="application/pdf",
                storage_key=dm_key,
            )
        )
        await session.commit()

    try:
        async with session_scope() as session:
            keys = await SqlAttachmentCleanupRepository(session).referenced_storage_keys()
        assert room_key in keys, "union 漏了 chat_room_attachment"
        assert dm_key in keys, "union 漏了 dm_attachment"
    finally:
        async with session_scope() as session:
            await session.execute(
                delete(ChatRoomAttachment).where(
                    ChatRoomAttachment.storage_key == room_key
                )
            )
            await session.execute(
                delete(DmAttachment).where(DmAttachment.storage_key == dm_key)
            )
            await session.commit()