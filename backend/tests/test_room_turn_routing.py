"""群聊轮落点回归（bug：@agent 的回复没进对应的群）。

口径（`docs/agent-lifecycle.md` §7.5）：`done` 由服务端按 batch_id 决定回复落哪——
`room{room_id}-{cmid}-{agent_id}` 落房间、不写单聊；`turn-{cmid}` 落单聊。
listener 的 `room_reply` 只是兜底，同 `dedupe_key` 幂等。
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.agent.application.rooms import (
    AppendRoomAgentReply,
    normalize_room_batch_id,
    parse_room_batch_id,
    room_batch_id,
    room_batch_source,
    room_digest_batch_id,
)
from app.agent.application.turns import AppendTurnEvents
from app.agent.domain.models import ConversationEventKind, RoomSender
from app.shared.kernel.errors import Forbidden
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
    # 评审 F3：非 ASCII 十进制房号与超长/超 int64 数字头都按非法 batch 处理——
    # 上标 `²` 能过 isdigit() 但 int() 抛 ValueError（线上 500），全角会悄悄解析成别的房号。
    agent = agent_uuid(7)
    assert parse_room_batch_id(f"room²-c1-{agent}") is None
    assert parse_room_batch_id(f"room１２３-c1-{agent}") is None
    assert parse_room_batch_id(f"room{'9' * 30}-c1-{agent}") is None
    assert parse_room_batch_id(f"room9999999999999999999-c1-{agent}") is None  # > int64


def test_normalize_room_batch_id() -> None:
    """评审 F4：同一轮 batch 的合法变体（空白 / UUID 大小写）归一到同一去重槽位。"""
    agent = agent_uuid(7)
    canonical = room_batch_id(5, agent, "c1")
    assert normalize_room_batch_id(f"  {canonical}  ") == canonical
    assert normalize_room_batch_id(f"room5-c1-{str(agent).upper()}") == canonical
    # 非群聊 / 非法 batch 只 strip，不猜结构（去重键仍按 `(agent_id, batch)` 隔离）。
    assert normalize_room_batch_id(" turn-c1 ") == "turn-c1"
    assert normalize_room_batch_id(f"room²-c1-{agent}") == f"room²-c1-{agent}"


def test_room_batch_source() -> None:
    """唤醒来源：人 @ agent → client_message_id；agentA @ agentB → mention 消息 id；digest 不引用。"""
    agent = agent_uuid(7)
    assert room_batch_source(room_batch_id(3, agent, "c1")) == ("client", "c1")
    assert room_batch_source(room_batch_id(3, agent, "mention42")) == ("mention", 42)
    assert room_batch_source(room_digest_batch_id(3, agent, 12345)) is None
    assert room_batch_source(room_batch_id(3, agent, "")) is None
    assert room_batch_source("turn-c1") is None
    assert room_batch_source("") is None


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


async def test_group_turn_error_materializes_failure_into_room_history() -> None:
    """群聊轮的 provider 失败也要落房间历史（meta.failure），刷新后不消失（item 541）。"""
    rooms = FakeRoomRepo()
    conversations = FakeConversationRepo()
    chat = FakeChatRepo()
    room = await rooms.create_room(owner_user_id=7, name="早盘", agent_ids=[agent_uuid(1)])
    batch = room_batch_id(room.id, agent_uuid(1), "quota-1")
    events = [
        (
            ConversationEventKind.ERROR,
            {
                "message": "Insufficient Balance",
                "code": "quota",
                "prompt_submitted": True,
                "uncertain": True,
            },
            "run-1:error",
        )
    ]
    use_case = AppendTurnEvents(conversations, chat, rooms)  # type: ignore[arg-type]

    first = await use_case.execute(agent_id=agent_uuid(1), batch_id=batch, events=events)
    replay = await use_case.execute(agent_id=agent_uuid(1), batch_id=batch, events=events)

    mine = [m for m in rooms.messages if m.room_id == room.id]
    assert len(mine) == 1
    assert mine[0].content.startswith("本轮执行失败：")
    assert "Insufficient Balance" in mine[0].content
    assert mine[0].meta["failure"]["code"] == "quota"
    assert mine[0].meta["failure"]["uncertain"] is True
    assert mine[0].meta["failure"]["prompt_submitted"] is True
    assert first["message"]["room_id"] == room.id
    assert first["message"]["failure"]["code"] == "quota"
    assert replay["message"]["id"] == first["message"]["id"]
    # 群聊轮只写房间，不落到单聊
    assert chat.chat == []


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


async def test_agent_cannot_reply_with_peer_agents_batch() -> None:
    """审计 P2-4：batch 内嵌的 agent 不是调用者 → 403，不落消息、不占去重槽位。"""
    rooms = FakeRoomRepo()
    alpha, beta = agent_uuid(1), agent_uuid(2)
    room = await rooms.create_room(owner_user_id=7, name="早盘", agent_ids=[alpha, beta])
    batch_for_alpha = room_batch_id(room.id, alpha, "c1")

    with pytest.raises(Forbidden) as excinfo:
        await AppendRoomAgentReply(rooms).execute(  # type: ignore[arg-type]
            room_id=room.id, agent_id=beta, content="替 alpha 回复", batch_id=batch_for_alpha
        )
    assert excinfo.value.code == "room.batch_id_agent_mismatch"
    assert rooms.messages == []


async def test_group_turn_with_peer_agents_batch_falls_back_to_dm() -> None:
    """审计 P2-4：轮次携带他人的 batch → 按「不是群聊轮」退回单聊，不能写进房间。"""
    rooms = FakeRoomRepo()
    conversations = FakeConversationRepo()
    chat = FakeChatRepo()
    alpha, beta = agent_uuid(1), agent_uuid(2)
    room = await rooms.create_room(owner_user_id=7, name="早盘", agent_ids=[alpha, beta])

    fact = await AppendTurnEvents(conversations, chat, rooms).execute(  # type: ignore[arg-type]
        agent_id=beta,
        batch_id=room_batch_id(room.id, alpha, "c1"),
        events=[(DONE, {"text": "我看好银行"}, "e1")],
    )

    assert rooms.messages == []
    assert [m.content for m in chat.chat] == ["我看好银行"]
    assert "room_id" not in fact["message"]


async def test_agent_reply_quotes_the_user_message_it_was_mentioned_in() -> None:
    """人 @ agent：batch 里编码 client_message_id，回复自动引用那条用户消息。"""
    rooms = FakeRoomRepo()
    conversations = FakeConversationRepo()
    chat = FakeChatRepo()
    agent = agent_uuid(1)
    room = await rooms.create_room(owner_user_id=7, name="早盘", agent_ids=[agent])
    source = await rooms.append_message(
        room_id=room.id,
        sender=RoomSender.USER,
        sender_id=7,
        content="@阿戊 今天怎么看银行？",
        dedupe_key="room-user:c1",
        mentions=[agent],
    )

    fact = await AppendTurnEvents(conversations, chat, rooms).execute(  # type: ignore[arg-type]
        agent_id=agent,
        batch_id=room_batch_id(room.id, agent, "c1"),
        events=[(DONE, {"text": "看多银行"}, "e1")],
    )

    assert fact["message"]["reply_to_id"] == source.id
    assert fact["message"]["reply_to"]["content"] == "@阿戊 今天怎么看银行？"
    assert chat.chat == []


async def test_agent_reply_quotes_peer_agent_mention() -> None:
    """agentA @ agentB：源消息 id 直接编码在 batch 的 `mention{id}` 段里。"""
    rooms = FakeRoomRepo()
    alpha, beta = agent_uuid(1), agent_uuid(2)
    room = await rooms.create_room(owner_user_id=7, name="早盘", agent_ids=[alpha, beta])
    peer = await rooms.append_message(
        room_id=room.id,
        sender=RoomSender.AGENT,
        sender_id=alpha,
        content="@beta 你怎么看银行？",
    )

    fact = await AppendRoomAgentReply(rooms).execute(  # type: ignore[arg-type]
        room_id=room.id,
        agent_id=beta,
        content="看多",
        batch_id=room_batch_id(room.id, beta, f"mention{peer.id}"),
    )

    assert fact["message"]["reply_to_id"] == peer.id
    assert fact["message"]["reply_to"]["sender_id"] == alpha


async def test_digest_wake_does_not_quote_any_message() -> None:
    """digest 唤醒没有单一源消息：即使房里有人发过言，回复也不带引用。"""
    rooms = FakeRoomRepo()
    agent = agent_uuid(1)
    room = await rooms.create_room(owner_user_id=7, name="早盘", agent_ids=[agent])
    await rooms.append_message(
        room_id=room.id,
        sender=RoomSender.USER,
        sender_id=7,
        content="随便聊聊",
        dedupe_key="room-user:c1",
    )

    fact = await AppendRoomAgentReply(rooms).execute(  # type: ignore[arg-type]
        room_id=room.id,
        agent_id=agent,
        content="摘要回复",
        batch_id=room_digest_batch_id(room.id, agent, 12345),
    )

    assert fact["message"]["reply_to_id"] is None


async def test_agent_reply_without_source_message_quotes_nothing() -> None:
    """源消息找不到（消息被删 / 旧 batch / 跨房间）：不引用、不崩，回复照常落库。"""
    rooms = FakeRoomRepo()
    agent = agent_uuid(1)
    room = await rooms.create_room(owner_user_id=7, name="早盘", agent_ids=[agent])

    mention = await AppendRoomAgentReply(rooms).execute(  # type: ignore[arg-type]
        room_id=room.id,
        agent_id=agent,
        content="回给一条不存在的消息",
        batch_id=room_batch_id(room.id, agent, "mention999"),
    )
    client = await AppendRoomAgentReply(rooms).execute(  # type: ignore[arg-type]
        room_id=room.id,
        agent_id=agent,
        content="回给一条没有源消息的 client id",
        batch_id=room_batch_id(room.id, agent, "c404"),
    )

    assert mention["message"]["reply_to_id"] is None
    assert mention["message"]["reply_to"] is None
    assert client["message"]["reply_to_id"] is None
    assert [m.content for m in rooms.messages] == [
        "回给一条不存在的消息",
        "回给一条没有源消息的 client id",
    ]


async def test_group_turn_persists_process_blocks_and_error_blocks() -> None:
    """群聊回复与单聊同口径：成功/失败都把过程 blocks 落进 meta，刷新后历史过程不丢。"""
    rooms = FakeRoomRepo()
    conversations = FakeConversationRepo()
    chat = FakeChatRepo()
    room = await rooms.create_room(owner_user_id=7, name="早盘", agent_ids=[agent_uuid(1)])
    batch = room_batch_id(room.id, agent_uuid(1), "proc-1")
    use_case = AppendTurnEvents(conversations, chat, rooms)  # type: ignore[arg-type]

    done = await use_case.execute(
        agent_id=agent_uuid(1),
        batch_id=batch,
        events=[
            (ConversationEventKind.BLOCK, {"block": {"type": "thinking", "text": "先看盘口"}}, "b1"),
            (
                ConversationEventKind.TOOL_RESULT,
                {"call_id": "c1", "status": "ok", "blocks": [
                    {"type": "quote", "tool_use_id": "c1", "code": "600000"},
                ]},
                "b2",
            ),
            (ConversationEventKind.DONE, {"text": "看多银行"}, "b3"),
        ],
    )

    mine = [m for m in rooms.messages if m.room_id == room.id]
    assert [b["type"] for b in mine[0].meta["blocks"]] == ["thinking", "quote"]
    assert [b["type"] for b in done["message"]["blocks"]] == ["thinking", "quote"]
    assert chat.chat == []

    err_batch = room_batch_id(room.id, agent_uuid(1), "proc-2")
    failed = await use_case.execute(
        agent_id=agent_uuid(1),
        batch_id=err_batch,
        events=[
            (ConversationEventKind.BLOCK, {"block": {"type": "thinking", "text": "再试一次"}}, "e1"),
            (
                ConversationEventKind.ERROR,
                {"message": "Insufficient Balance", "code": "quota", "retryable": False},
                "e2",
            ),
        ],
    )
    mine = [m for m in rooms.messages if m.room_id == room.id]
    assert len(mine) == 2
    assert mine[1].meta["failure"]["code"] == "quota"
    assert [b["type"] for b in mine[1].meta["blocks"]] == ["thinking"]
    assert [b["type"] for b in failed["message"]["blocks"]] == ["thinking"]
