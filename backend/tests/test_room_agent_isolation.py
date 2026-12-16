"""agent 侧读房间消息（交接卡）不越权：跨 owner / 不在房内一律 404。"""
from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from app.agent.application.rooms import ListRoomMessagesForAgent
from app.agent.domain.models import ChatRoom, RoomMessage, RoomSender
from app.shared.kernel.errors import InvalidArgument, NotFound


class FakeRoomRepo:
    def __init__(self, room: ChatRoom, messages: list[RoomMessage]) -> None:
        self.room = room
        self.messages = messages
        self.calls: list[dict] = []

    async def get_room(self, *, room_id: int) -> ChatRoom | None:
        return self.room if self.room.id == room_id else None

    async def list_messages(self, **kwargs) -> list[RoomMessage]:
        self.calls.append(kwargs)
        return self.messages


def _room(*, owner: UUID, agents: list[UUID]) -> ChatRoom:
    return ChatRoom(id=12, owner_user_id=owner, name="研究组", agent_ids=agents)


async def test_agent_room_read_is_scoped_to_owner_and_membership() -> None:
    owner, other = uuid4(), uuid4()
    agent = uuid4()
    repo = FakeRoomRepo(_room(owner=owner, agents=[agent]), [])

    # owner 对、agent 在房内：能读
    await ListRoomMessagesForAgent(repo).execute(
        agent_id=agent, owner_user_id=owner, room_id=12
    )

    for bad_owner, bad_agent in ((other, agent), (owner, uuid4()), (None, agent)):
        with pytest.raises(NotFound) as exc:
            await ListRoomMessagesForAgent(repo).execute(
                agent_id=bad_agent, owner_user_id=bad_owner, room_id=12
            )
        assert exc.value.code == "room.not_found"


async def test_agent_room_read_filters_system_and_never_returns_attachments() -> None:
    owner, agent = uuid4(), uuid4()
    room = _room(owner=owner, agents=[agent])
    messages = [
        RoomMessage(
            id=1,
            room_id=12,
            sender=RoomSender.USER,
            sender_id=owner,
            content="看下这条",
            created_at=datetime(2027, 1, 15, 10, 0, tzinfo=UTC),
        ),
        RoomMessage(
            id=2,
            room_id=12,
            sender=RoomSender.SYSTEM,
            sender_id=None,
            content="@某人 未命中",
        ),
        RoomMessage(
            id=3,
            room_id=12,
            sender=RoomSender.AGENT,
            sender_id=agent,
            content="收到",
            recalled_at=datetime(2027, 1, 15, 10, 5, tzinfo=UTC),
        ),
    ]
    repo = FakeRoomRepo(room, messages)

    fact = await ListRoomMessagesForAgent(repo).execute(
        agent_id=agent, owner_user_id=owner, room_id=12, limit=8
    )

    assert [item["id"] for item in fact["items"]] == [1, 3]
    assert fact["items"][1]["recalled"] is True
    assert "attachments" not in fact["items"][0]
    with pytest.raises(InvalidArgument):
        await ListRoomMessagesForAgent(repo).execute(
            agent_id=agent, owner_user_id=owner, room_id=12, limit=51
        )
