"""群聊轮落点回归（bug：@agent 的回复没进对应的群）。

口径（`docs/agent-lifecycle.md` §7.5）：`done` 由服务端按 batch_id 决定回复落哪——
`room{room_id}-{cmid}-{agent_id}` 落房间、不写单聊；`turn-{cmid}` 落单聊。
listener 的 `room_reply` 只是兜底，同 `dedupe_key` 幂等。
"""
from __future__ import annotations

from datetime import UTC, datetime

from app.agent.application.rooms import (
    AppendRoomAgentReply,
    parse_room_batch_id,
    room_batch_id,
)
from app.agent.application.turns import AppendTurnEvents
from app.agent.domain.models import ConversationEventKind
from tests.identity_fixtures import agent_uuid
from tests.test_rooms import FakeRoomRepo
from tests.test_turn_stream import FakeChatRepo, FakeConversationRepo

DONE = ConversationEventKind.DONE


def test_parse_room_batch_id() -> None:
    assert parse_room_batch_id(room_batch_id(3, agent_uuid(7), "c1")) == (3, agent_uuid(7))
    # client_message_id 自带 `-`（前端 `room-<ts36>-<rand>`）也要解析对
    assert parse_room_batch_id(room_batch_id(12, agent_uuid(5), "room-lx1a-9f3k2z")) == (12, agent_uuid(5))
    assert parse_room_batch_id(f"room4--{agent_uuid(9)}") == (4, agent_uuid(9))
    assert parse_room_batch_id("turn-c1") is None
    assert parse_room_batch_id("room-abc") is None
    assert parse_room_batch_id("room3-abc") is None
    assert parse_room_batch_id("") is None


async def test_group_turn_reply_goes_to_its_room_not_dm() -> None:
    rooms = FakeRoomRepo()
    conversations = FakeConversationRepo()
    chat = FakeChatRepo()
    room = await rooms.create_room(owner_user_id=7, name="早盘", agent_ids=[agent_uuid(1), agent_uuid(2)])
    other = await rooms.create_room(owner_user_id=7, name="午盘", agent_ids=[agent_uuid(1)])

    fact = await AppendTurnEvents(conversations, chat, rooms).execute(  # type: ignore[arg-type]
        agent_id=agent_uuid(1),
        batch_id=room_batch_id(room.id, agent_uuid(1), "c1"),
        events=[(DONE, {"text": "我看好银行"}, "e1")],
    )

    # 回复落在 @ 它的那个群，别的群没有
    mine = [m for m in rooms.messages if m.room_id == room.id]
    assert [m.content for m in mine] == ["我看好银行"]
    assert mine[0].sender.value == "agent"
    assert mine[0].sender_id == agent_uuid(1)
    assert [m for m in rooms.messages if m.room_id == other.id] == []
    # 群聊轮不再写单聊（否则用户在单聊里看到群里的回答）
    assert chat.chat == []
    assert fact["message"]["room_id"] == room.id
    assert fact["message"]["content"] == "我看好银行"
    # 会话列表摘要同步
    assert rooms.rooms[room.id].last_message_preview == "我看好银行"


async def test_dm_turn_still_materializes_into_dm() -> None:
    rooms = FakeRoomRepo()
    conversations = FakeConversationRepo()
    chat = FakeChatRepo()
    await rooms.create_room(owner_user_id=7, name="早盘", agent_ids=[agent_uuid(1)])

    fact = await AppendTurnEvents(conversations, chat, rooms).execute(  # type: ignore[arg-type]
        agent_id=agent_uuid(1),
        batch_id="turn-c1",
        events=[(DONE, {"text": "在线探测"}, "e1")],
    )

    assert [m.content for m in chat.chat] == ["在线探测"]
    assert rooms.messages == []
    assert "room_id" not in fact["message"]


async def test_group_turn_timeout_marks_partial_on_room_message() -> None:
    """群聊轮与单聊同一条落库路径：超时中断也写 `meta.partial` / `meta.timed_out`。

    旧实现只在单聊物化里加标记，群聊回灌把已产出的半截回复写成一条「正常收尾」。
    """
    rooms = FakeRoomRepo()
    conversations = FakeConversationRepo()
    chat = FakeChatRepo()
    room = await rooms.create_room(owner_user_id=7, name="早盘", agent_ids=[agent_uuid(1)])
    batch = room_batch_id(room.id, agent_uuid(1), "c9")

    fact = await AppendTurnEvents(conversations, chat, rooms).execute(  # type: ignore[arg-type]
        agent_id=agent_uuid(1),
        batch_id=batch,
        events=[
            (
                DONE,
                {"text": "先看银行，再等量能", "partial": True, "timed_out": True},
                "e1",
            )
        ],
    )

    mine = [m for m in rooms.messages if m.room_id == room.id]
    assert len(mine) == 1
    assert mine[0].content == "先看银行，再等量能"  # 已产出的正文不能丢
    assert mine[0].meta["partial"] is True
    assert mine[0].meta["timed_out"] is True
    assert mine[0].meta["batch_id"] == batch
    assert fact["message"]["room_id"] == room.id
    assert fact["message"]["partial"] is True
    assert fact["message"]["timed_out"] is True
    assert chat.chat == []


async def test_group_turn_normal_reply_has_no_partial_marker() -> None:
    """正常收尾的群聊回复不写 partial：别让每条回复都被当成「部分完成」。"""
    rooms = FakeRoomRepo()
    conversations = FakeConversationRepo()
    chat = FakeChatRepo()
    room = await rooms.create_room(owner_user_id=7, name="早盘", agent_ids=[agent_uuid(1)])

    fact = await AppendTurnEvents(conversations, chat, rooms).execute(  # type: ignore[arg-type]
        agent_id=agent_uuid(1),
        batch_id=room_batch_id(room.id, agent_uuid(1), "c10"),
        events=[(DONE, {"text": "说完了"}, "e1")],
    )

    mine = [m for m in rooms.messages if m.room_id == room.id]
    assert "partial" not in mine[0].meta
    assert "timed_out" not in mine[0].meta
    assert "partial" not in fact["message"]


async def test_group_turn_reply_is_idempotent_with_listener_repush() -> None:
    rooms = FakeRoomRepo()
    conversations = FakeConversationRepo()
    chat = FakeChatRepo()
    room = await rooms.create_room(owner_user_id=7, name="早盘", agent_ids=[agent_uuid(1)])
    batch = room_batch_id(room.id, agent_uuid(1), "c1")
    use_case = AppendTurnEvents(conversations, chat, rooms)  # type: ignore[arg-type]
    events = [(DONE, {"text": "看好银行"}, "e1")]

    first = await use_case.execute(agent_id=agent_uuid(1), batch_id=batch, events=events)
    second = await use_case.execute(agent_id=agent_uuid(1), batch_id=batch, events=events)
    # listener 兜底回灌同一条（旧链路）也不重复
    repush = await AppendRoomAgentReply(rooms).execute(  # type: ignore[arg-type]
        room_id=room.id, agent_id=agent_uuid(1), content="看好银行", batch_id=batch
    )

    assert first["message"]["id"] == second["message"]["id"] == repush["message"]["id"]
    assert repush["deduped"] is True
    assert len(rooms.messages) == 1
    assert chat.chat == []


async def test_group_turn_falls_back_to_dm_when_agent_left_the_room() -> None:
    rooms = FakeRoomRepo()
    conversations = FakeConversationRepo()
    chat = FakeChatRepo()
    room = await rooms.create_room(owner_user_id=7, name="早盘", agent_ids=[agent_uuid(1), agent_uuid(2)])
    await rooms.remove_members(room_id=room.id, agent_ids=[agent_uuid(1)])

    fact = await AppendTurnEvents(conversations, chat, rooms).execute(  # type: ignore[arg-type]
        agent_id=agent_uuid(1),
        batch_id=room_batch_id(room.id, agent_uuid(1), "c1"),
        events=[(DONE, {"text": "我看好银行"}, "e1")],
    )

    # 房间已不属于它：回复退回单聊，不丢、不越权写别人的群
    assert rooms.messages == []
    assert [m.content for m in chat.chat] == ["我看好银行"]
    assert "room_id" not in fact["message"]


async def test_group_turn_falls_back_to_dm_when_room_dissolved() -> None:
    rooms = FakeRoomRepo()
    conversations = FakeConversationRepo()
    chat = FakeChatRepo()
    room = await rooms.create_room(owner_user_id=7, name="早盘", agent_ids=[agent_uuid(1)])
    await rooms.update_room(
        room_id=room.id, archived_at=datetime(2026, 11, 21, 15, 0, tzinfo=UTC)
    )

    await AppendTurnEvents(conversations, chat, rooms).execute(  # type: ignore[arg-type]
        agent_id=agent_uuid(1),
        batch_id=room_batch_id(room.id, agent_uuid(1), "c1"),
        events=[(DONE, {"text": "我看好银行"}, "e1")],
    )

    assert rooms.messages == []
    assert [m.content for m in chat.chat] == ["我看好银行"]
