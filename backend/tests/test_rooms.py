"""群聊用例测试：@ 解析、投递幂等、房间越权（`docs/agent-lifecycle.md` §7.5）。"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from app.agent.application.rooms import (
    AppendRoomAgentReply,
    CreateRoom,
    ListRoomMessages,
    SendRoomMessage,
    parse_mentions,
    room_batch_id,
)
from app.agent.domain.models import ChatRoom, RoomMessage, RoomSender
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import InvalidArgument, NotFound

NOW = datetime(2026, 11, 21, 10, 0, 0, tzinfo=UTC)


class FakeRoomRepo:
    def __init__(self) -> None:
        self.rooms: dict[int, ChatRoom] = {}
        self.messages: list[RoomMessage] = []
        self._seq = 0

    async def create_room(
        self, *, owner_user_id: int, name: str, agent_ids: list[int], kind: str = "group"
    ) -> ChatRoom:
        self._seq += 1
        room = ChatRoom(
            id=self._seq,
            owner_user_id=owner_user_id,
            name=name,
            kind=kind,
            agent_ids=list(agent_ids),
            created_at=NOW,
        )
        self.rooms[room.id] = room
        return room

    async def list_rooms(self, *, owner_user_id: int) -> list[ChatRoom]:
        return [r for r in self.rooms.values() if r.owner_user_id == owner_user_id]

    async def get_room(self, *, room_id: int) -> ChatRoom | None:
        return self.rooms.get(room_id)

    async def add_members(self, *, room_id: int, agent_ids: list[int]) -> None:
        room = self.rooms[room_id]
        merged = list(dict.fromkeys([*room.agent_ids, *agent_ids]))
        self.rooms[room_id] = replace(room, agent_ids=merged)

    async def list_messages(
        self, *, room_id: int, after_id: int | None = None, limit: int = 50
    ) -> list[RoomMessage]:
        items = [m for m in self.messages if m.room_id == room_id]
        if after_id is not None:
            items = [m for m in items if m.id > after_id]
        return items[:limit]

    async def recent_messages(self, *, room_id: int, limit: int = 10) -> list[RoomMessage]:
        items = [m for m in self.messages if m.room_id == room_id]
        return items[-limit:]

    async def find_message_by_dedupe(
        self, *, room_id: int, dedupe_key: str
    ) -> RoomMessage | None:
        for message in self.messages:
            if message.room_id == room_id and message.meta.get("dedupe_key") == dedupe_key:
                return message
        return None

    async def append_message(
        self,
        *,
        room_id: int,
        sender: RoomSender | str,
        sender_id: int,
        content: str,
        batch_id: str | None = None,
        meta: dict | None = None,
        dedupe_key: str | None = None,
    ) -> RoomMessage:
        if dedupe_key:
            existing = await self.find_message_by_dedupe(
                room_id=room_id, dedupe_key=dedupe_key
            )
            if existing is not None:
                return existing
        payload = dict(meta or {})
        if batch_id:
            payload["batch_id"] = batch_id
        if dedupe_key:
            payload["dedupe_key"] = dedupe_key
        self._seq += 1
        message = RoomMessage(
            id=self._seq,
            room_id=room_id,
            sender=RoomSender(sender),
            sender_id=sender_id,
            content=content,
            batch_id=batch_id,
            meta=payload,
            created_at=NOW,
        )
        self.messages.append(message)
        return message


class FakeEvents:
    def __init__(self) -> None:
        self.events: list[NewEvent] = []

    async def execute(self, event: NewEvent):
        self.events.append(event)

        class _Receipt:
            def __init__(self, event_id: int, subject_id: int) -> None:
                self.event = type("E", (), {"id": event_id})()
                self.woken_agents = [subject_id]

        return _Receipt(len(self.events), int(event.subject_id))


def test_parse_mentions_matches_longest_name_first() -> None:
    names = {1: "阿戊", 2: "阿戊2", 3: "小北"}
    assert parse_mentions("@阿戊2 说说银行", names) == [2]
    assert parse_mentions("@阿戊 和 @小北 都来", names) == [1, 3]
    assert parse_mentions("@all 开会", names) == [1, 2, 3]
    assert parse_mentions("没人被叫到", names) == []


@pytest.mark.asyncio
async def test_create_room_rejects_foreign_agents() -> None:
    repo = FakeRoomRepo()
    with pytest.raises(NotFound):
        await CreateRoom(repo).execute(
            owner_user_id=7, name="讨论组", agent_ids=[1, 9], allowed_agent_ids={1, 2}
        )
    with pytest.raises(InvalidArgument):
        await CreateRoom(repo).execute(
            owner_user_id=7, name="  ", agent_ids=[1], allowed_agent_ids={1}
        )


@pytest.mark.asyncio
async def test_send_room_message_wakes_only_mentioned_agents() -> None:
    repo = FakeRoomRepo()
    events = FakeEvents()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1, 2])

    fact = await SendRoomMessage(repo, events).execute(
        room_id=room.id,
        owner_user_id=7,
        user_id=7,
        content="@阿戊 今天怎么看银行？",
        client_message_id="c1",
        agent_names={1: "阿戊", 2: "小北"},
    )

    assert fact["targets"] == [1]
    assert fact["woken_agents"] == [1]
    assert len(events.events) == 1
    event = events.events[0]
    assert event.type == "human.directive"
    assert event.subject_id == "1"
    assert event.payload["room_id"] == room.id
    assert event.payload["content"] == "@阿戊 今天怎么看银行？"
    assert event.payload["batch_id"] == room_batch_id(room.id, 1, "c1")
    # 上下文里至少有刚落下的这条用户消息
    assert any(line["content"].startswith("@阿戊") for line in event.payload["room_context"])
    assert event.origin == "human:room"


@pytest.mark.asyncio
async def test_send_room_message_is_idempotent_on_client_id() -> None:
    repo = FakeRoomRepo()
    events = FakeEvents()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    send = SendRoomMessage(repo, events)
    first = await send.execute(
        room_id=room.id,
        owner_user_id=7,
        user_id=7,
        content="@阿戊 你好",
        client_message_id="c9",
        agent_names={1: "阿戊"},
    )
    second = await send.execute(
        room_id=room.id,
        owner_user_id=7,
        user_id=7,
        content="@阿戊 你好",
        client_message_id="c9",
        agent_names={1: "阿戊"},
    )
    assert first["message"]["id"] == second["message"]["id"]
    assert first["deduped"] is False
    assert second["deduped"] is True
    # 重发同一条：只落一条消息、只投一次 directive
    assert second["woken_agents"] == []
    assert len(repo.messages) == 1
    assert len(events.events) == 1
    assert len(repo.messages) == 1
    # 同一条消息重发仍会投一次事件（dedupe_key 由事件中枢吸收），但不会多出一条房间消息
    assert second["message"]["content"] == "@阿戊 你好"


@pytest.mark.asyncio
async def test_send_room_message_rejects_other_owners_room() -> None:
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    with pytest.raises(NotFound):
        await SendRoomMessage(repo, FakeEvents()).execute(
            room_id=room.id, owner_user_id=8, user_id=8, content="hi", agent_names={1: "阿戊"}
        )


@pytest.mark.asyncio
async def test_list_room_messages_checks_owner() -> None:
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    listed = await ListRoomMessages(repo).execute(room_id=room.id, owner_user_id=7)
    assert listed["count"] == 0
    with pytest.raises(NotFound):
        await ListRoomMessages(repo).execute(room_id=room.id, owner_user_id=8)


@pytest.mark.asyncio
async def test_append_agent_reply_is_idempotent_per_batch() -> None:
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    reply = AppendRoomAgentReply(repo)
    first = await reply.execute(
        room_id=room.id, agent_id=1, content="我看好银行", batch_id="b1"
    )
    second = await reply.execute(
        room_id=room.id, agent_id=1, content="我看好银行", batch_id="b1"
    )
    assert first["deduped"] is False
    assert second["deduped"] is True
    assert first["message"]["id"] == second["message"]["id"]
    assert first["message"]["sender"] == "agent"
    assert len(repo.messages) == 1
