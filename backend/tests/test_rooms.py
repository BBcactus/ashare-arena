"""群聊用例测试（`docs/chat-ui.md` §5）：@ 解析、投递幂等、未读/已读、引用快照、撤回、群管理。"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.agent.application.rooms import (
    AddRoomMembers,
    AppendRoomAgentReply,
    CreateRoom,
    DissolveRoom,
    ListRoomMessages,
    ListRooms,
    MarkRoomRead,
    RecallRoomMessage,
    RemoveRoomMembers,
    RenameRoom,
    SendRoomMessage,
    parse_mentions,
    room_batch_id,
)
from app.agent.domain.models import (
    DIGEST_WINDOW_SECONDS,
    REPLY_MODE_MENTION,
    ROOM_ACTIVITY_KINDS,
    ChatRoom,
    RecallActor,
    ReplySnapshot,
    RoomMessage,
    RoomSender,
)
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import DomainError, InvalidArgument, NotFound
from tests.identity_fixtures import agent_uuid

NOW = datetime(2026, 11, 21, 10, 0, 0, tzinfo=UTC)


def _is_activity(message: RoomMessage) -> bool:
    """系统活动行（digest 投递记录 / 已跳过）：不计未读、不进列表摘要与 agent 上下文。"""
    return message.meta.get("kind") in ROOM_ACTIVITY_KINDS


class FakeRoomRepo:
    """内存版 `RoomRepositoryPort`：行为与 SQL 实现对齐（游标、摘要、引用快照）。"""

    def __init__(self) -> None:
        self.rooms: dict[int, ChatRoom] = {}
        self.members: dict[int, list[int]] = {}
        self.messages: list[RoomMessage] = []
        self.attachments: dict[int, list] = {}
        #: 撤回时要软取消的未派发房间队列项（message_id -> item ids），由用例预置。
        self.queued_item_ids: dict[int, list[int]] = {}
        #: 记录取消/撤回调用顺序，证明「先取消队列项，再标记撤回」。
        self.calls: list[str] = []
        self._seq = 0

    async def create_room(
        self,
        *,
        owner_user_id: int,
        name: str,
        agent_ids: list[int],
        kind: str = "group",
        reply_mode: str = REPLY_MODE_MENTION,
        digest_window_seconds: int = DIGEST_WINDOW_SECONDS,
    ) -> ChatRoom:
        self._seq += 1
        room = ChatRoom(
            id=self._seq,
            owner_user_id=owner_user_id,
            name=name,
            kind=kind,
            reply_mode=reply_mode,
            digest_window_seconds=digest_window_seconds,
            agent_ids=list(agent_ids),
            created_at=NOW,
        )
        self.rooms[room.id] = room
        self.members[room.id] = list(agent_ids)
        return room

    async def list_rooms(
        self, *, owner_user_id: int, with_preview: bool = False
    ) -> list[ChatRoom]:
        out: list[ChatRoom] = []
        for room in self.rooms.values():
            if room.owner_user_id != owner_user_id or room.archived_at is not None:
                continue
            if not with_preview:
                out.append(room)
                continue
            mine = [m for m in self.messages if m.room_id == room.id]
            visible = [m for m in mine if not _is_activity(m)]
            last = visible[-1] if visible else None
            unread = sum(
                1
                for m in visible
                if m.sender is not RoomSender.USER
                and m.id > room.owner_last_read_seq
                and m.recalled_at is None
            )
            out.append(
                replace(
                    room,
                    unread=unread,
                    last_message=(
                        {
                            "message_id": last.id,
                            "sender_type": last.sender.value,
                            "sender_id": last.sender_id,
                            "sender_label": "",
                            "text": last.content[:80],
                            "has_reply": last.reply_to_id is not None,
                            "recalled": last.recalled_at is not None,
                        }
                        if last
                        else None
                    ),
                )
            )
        return out

    async def get_room(self, *, room_id: int) -> ChatRoom | None:
        return self.rooms.get(room_id)

    async def update_room(
        self,
        *,
        room_id: int,
        name: str | None = None,
        archived_at: datetime | None = None,
        reply_mode: str | None = None,
        digest_window_seconds: int | None = None,
    ) -> None:
        room = self.rooms[room_id]
        self.rooms[room_id] = replace(
            room,
            name=name or room.name,
            archived_at=archived_at or room.archived_at,
            reply_mode=reply_mode or room.reply_mode,
            digest_window_seconds=(
                digest_window_seconds
                if digest_window_seconds is not None
                else room.digest_window_seconds
            ),
        )

    async def add_members(self, *, room_id: int, agent_ids: list[int]) -> None:
        merged = list(dict.fromkeys([*self.members[room_id], *agent_ids]))
        self.members[room_id] = merged
        self.rooms[room_id] = replace(self.rooms[room_id], agent_ids=merged)

    async def remove_members(self, *, room_id: int, agent_ids: list[int]) -> None:
        kept = [a for a in self.members[room_id] if a not in set(agent_ids)]
        self.members[room_id] = kept
        self.rooms[room_id] = replace(self.rooms[room_id], agent_ids=kept)

    async def list_messages(
        self,
        *,
        room_id: int,
        after_id: int | None = None,
        before_id: int | None = None,
        limit: int = 50,
    ) -> list[RoomMessage]:
        items = [m for m in self.messages if m.room_id == room_id]
        if after_id is not None:
            return [self._with_replies(m) for m in items if m.id > after_id][:limit]
        if before_id is not None:
            return [self._with_replies(m) for m in items if m.id < before_id][-limit:]
        # 与 SQL 实现一致：首次进入取「最近 N 条」
        return [self._with_replies(m) for m in items[-limit:]]

    async def get_message(self, *, room_id: int, message_id: int) -> RoomMessage | None:
        for message in self.messages:
            if message.room_id == room_id and message.id == message_id:
                return self._with_replies(message)
        return None

    async def recent_messages(self, *, room_id: int, limit: int = 10) -> list[RoomMessage]:
        items = [
            m
            for m in self.messages
            if m.room_id == room_id
            and m.recalled_at is None
            and not _is_activity(m)
        ]
        return [self._with_replies(m) for m in items[-limit:]]

    async def find_message_by_dedupe(
        self, *, room_id: int, dedupe_key: str
    ) -> RoomMessage | None:
        for message in self.messages:
            if message.room_id == room_id and message.meta.get("dedupe_key") == dedupe_key:
                return message
        return None

    async def message_attachments(
        self, *, message_ids: list[int]
    ) -> dict[int, list]:
        return {mid: self.attachments[mid] for mid in message_ids if mid in self.attachments}

    async def add_attachments(self, *, message_id: int, items: list[dict]) -> list:
        bucket = self.attachments.setdefault(message_id, [])
        for idx, item in enumerate(items, start=1):
            bucket.append(SimpleNamespace(id=len(bucket) + idx, message_id=message_id, **item))
        return list(bucket)

    async def get_attachment(self, *, attachment_id: int):
        for bucket in self.attachments.values():
            for item in bucket:
                if item.id == attachment_id:
                    return item
        return None

    def _snapshot(self, reply_to_id: int | None) -> tuple[int | None, ReplySnapshot | None]:
        if not reply_to_id:
            return None, None
        target = next((m for m in self.messages if m.id == reply_to_id), None)
        if target is None:
            return reply_to_id, None
        return reply_to_id, ReplySnapshot(
            id=target.id,
            sender=target.sender,
            sender_id=target.sender_id,
            sender_name="",
            content=target.content[:200],
            recalled=target.recalled_at is not None,
        )

    def _with_replies(self, message: RoomMessage) -> RoomMessage:
        """读时重算引用快照（对齐 SQL 实现的 `_with_replies`）：目标撤回后引用块要跟着变。"""
        if message.reply_to_id is None:
            return message
        _, snapshot = self._snapshot(message.reply_to_id)
        return replace(message, reply_to=snapshot)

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
        reply_to_id: int | None = None,
        mentions: list[int] | None = None,
    ) -> RoomMessage:
        if dedupe_key:
            existing = await self.find_message_by_dedupe(
                room_id=room_id, dedupe_key=dedupe_key
            )
            if existing is not None:
                # 与 SQL 实现同口径：命中返回旧消息并标记 deduped（用例据此跳过副作用）
                return replace(existing, deduped=True)
        payload = dict(meta or {})
        if batch_id:
            payload["batch_id"] = batch_id
        if dedupe_key:
            payload["dedupe_key"] = dedupe_key
        self._seq += 1
        reply_to_id, reply_to = self._snapshot(reply_to_id)
        message = RoomMessage(
            id=self._seq,
            room_id=room_id,
            sender=RoomSender(sender),
            sender_id=sender_id,
            content=content,
            batch_id=batch_id,
            meta=payload,
            created_at=NOW,
            reply_to_id=reply_to_id,
            reply_to=reply_to,
            mentions=list(mentions or []),
        )
        self.messages.append(message)
        return message

    async def touch_room(
        self, *, room_id: int, message_id: int, preview: str, at: datetime | None = None
    ) -> None:
        room = self.rooms[room_id]
        self.rooms[room_id] = replace(
            room, last_message_at=at or NOW, last_message_preview=preview[:80]
        )

    async def set_read_cursor(self, *, room_id: int, seq: int) -> None:
        room = self.rooms[room_id]
        self.rooms[room_id] = replace(
            room, owner_last_read_seq=max(int(room.owner_last_read_seq), int(seq))
        )

    async def recall_message(
        self,
        *,
        room_id: int,
        message_id: int,
        at: datetime,
        recalled_by: str,
        recalled_reason: str | None = None,
    ) -> None:
        self.calls.append("recall_message")
        self.messages = [
            replace(m, recalled_at=at, recalled_by=recalled_by, recalled_reason=recalled_reason)
            if m.id == message_id
            else m
            for m in self.messages
        ]

    async def cancel_undispatched_room_queue_items(
        self, *, room_id: int, message_id: int, at: datetime
    ) -> list[int]:
        self.calls.append("cancel_undispatched_room_queue_items")
        return list(self.queued_item_ids.pop(message_id, []))


class FakeEvents:
    """内存版 `PublishEvent`：记「投了哪些事件、唤醒了谁、什么时候投的」。

    `recent_targets` 是 digest 的 10 分钟滑窗查询（真实实现在 SQL 里按
    `subject_type='room'` + `payload.target_agent_id` 收敛），假实现按内存时间戳过滤。
    """

    def __init__(self) -> None:
        self.events: list[NewEvent] = []
        self.published_at: list[datetime] = []
        # 注入时钟：档位窗口测试要跨 10 分钟 / 1 小时，不能等真实时间
        self.now: datetime | None = None

    async def execute(self, event: NewEvent):
        self.events.append(event)
        self.published_at.append(self.now or datetime.now(UTC))
        target = event.payload.get("target_agent_id")
        woken = [int(target)] if target is not None else [int(event.subject_id)]

        class _Receipt:
            def __init__(self, event_id: int, woken_agents: list[int]) -> None:
                self.event = type("E", (), {"id": event_id})()
                self.woken_agents = woken_agents

        return _Receipt(len(self.events), woken)

    async def recent_targets(
        self, *, event_type: str, room_id: int, since: datetime, limit: int = 200
    ) -> set[int]:
        targets: set[int] = set()
        for event, at in list(zip(self.events, self.published_at, strict=False))[-limit:]:
            if event.type != event_type or at < since:
                continue
            if event.payload.get("room_id") != room_id:
                continue
            agent_id = event.payload.get("target_agent_id")
            if agent_id is not None:
                targets.add(int(agent_id))
        return targets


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
    assert fact["message"]["mentions"] == [1]
    # 摘要同事务更新（会话列表直接可用）
    assert repo.rooms[room.id].last_message_preview.startswith("@阿戊")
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
async def test_send_room_message_keeps_reply_snapshot() -> None:
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    send = SendRoomMessage(repo, FakeEvents())
    first = await send.execute(
        room_id=room.id, owner_user_id=7, user_id=7, content="@阿戊 第一句", agent_names={1: "阿戊"}
    )
    second = await send.execute(
        room_id=room.id,
        owner_user_id=7,
        user_id=7,
        content="补充一下",
        agent_names={1: "阿戊"},
        reply_to_id=first["message"]["id"],
    )
    reply = second["message"]["reply_to"]
    assert reply["id"] == first["message"]["id"]
    assert reply["sender"] == "user"
    assert reply["sender_name"] == "我"
    assert "第一句" in reply["content"]


@pytest.mark.asyncio
async def test_send_room_message_rejects_missing_reply() -> None:
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    with pytest.raises(DomainError) as raised:
        await SendRoomMessage(repo, FakeEvents()).execute(
            room_id=room.id,
            owner_user_id=7,
            user_id=7,
            content="引用不存在的消息",
            agent_names={1: "阿戊"},
            reply_to_id=999,
        )
    assert raised.value.code == "room.reply_not_found"


@pytest.mark.asyncio
async def test_list_room_messages_checks_owner() -> None:
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    listed = await ListRoomMessages(repo).execute(room_id=room.id, owner_user_id=7)
    assert listed["count"] == 0
    assert listed["has_more"] is False
    with pytest.raises(NotFound):
        await ListRoomMessages(repo).execute(room_id=room.id, owner_user_id=8)


@pytest.mark.asyncio
async def test_list_room_messages_pages_up_with_before_id() -> None:
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    for i in range(5):
        await repo.append_message(
            room_id=room.id, sender=RoomSender.USER, sender_id=7, content=f"m{i}"
        )
    page = await ListRoomMessages(repo).execute(room_id=room.id, owner_user_id=7, limit=2)
    assert [m["content"] for m in page["items"]] == ["m3", "m4"]
    assert page["has_more"] is True
    older = await ListRoomMessages(repo).execute(
        room_id=room.id, owner_user_id=7, before_id=page["items"][0]["id"], limit=2
    )
    assert [m["content"] for m in older["items"]] == ["m1", "m2"]


@pytest.mark.asyncio
async def test_unread_counts_and_mark_read_is_idempotent() -> None:
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[agent_uuid(1)])
    await repo.append_message(
        room_id=room.id, sender=RoomSender.AGENT, sender_id=agent_uuid(1), content="我看好银行"
    )
    await repo.append_message(
        room_id=room.id, sender=RoomSender.AGENT, sender_id=agent_uuid(1), content="也在看券商"
    )
    listed = await ListRooms(repo).execute(owner_user_id=7, agent_names={agent_uuid(1): "阿戊"})
    assert listed["items"][0]["unread"] == 2
    assert listed["items"][0]["last_message"]["sender_label"] == "阿戊"
    assert listed["total_unread"] == 2

    latest = repo.messages[-1].id
    read = MarkRoomRead(repo)
    first = await read.execute(room_id=room.id, owner_user_id=7, last_read_id=latest)
    assert first["owner_last_read_seq"] == latest
    # 游标只前进：再传一个更小的 id 不会回退
    again = await read.execute(room_id=room.id, owner_user_id=7, last_read_id=1)
    assert again["owner_last_read_seq"] == latest
    after = await ListRooms(repo).execute(owner_user_id=7, agent_names={agent_uuid(1): "阿戊"})
    assert after["items"][0]["unread"] == 0


OWNER = RecallActor(user_id=7, owned_agent_ids=frozenset({1}))
AGENT_ONE = RecallActor(agent_id=1)


@pytest.mark.asyncio
async def test_recall_within_window_and_expiry() -> None:
    # owner 撤自己发在群里的（已有能力，保留）
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    message = await repo.append_message(
        room_id=room.id, sender=RoomSender.USER, sender_id=7, content="发错了"
    )
    recall = RecallRoomMessage(repo)
    early = await recall.execute(
        room_id=room.id,
        owner_user_id=7,
        actor=OWNER,
        message_id=message.id,
        now=NOW + timedelta(seconds=30),
    )
    assert early["recalled_at"] is not None
    assert (await repo.get_message(room_id=room.id, message_id=message.id)).recalled_by == "human:7"
    # 撤回后未读不计
    listed = await ListRooms(repo).execute(owner_user_id=7, agent_names={1: "阿戊"})
    assert listed["items"][0]["unread"] == 0

    other = await repo.append_message(
        room_id=room.id, sender=RoomSender.USER, sender_id=7, content="另一条"
    )
    with pytest.raises(DomainError) as raised:
        await recall.execute(
            room_id=room.id,
            owner_user_id=7,
            actor=OWNER,
            message_id=other.id,
            now=NOW + timedelta(seconds=121),
        )
    assert raised.value.code == "room.recall_expired"


@pytest.mark.asyncio
async def test_room_recall_cancels_undispatched_queue_items() -> None:
    """撤回群消息时，各成员仍未派发的房间队列项一并软取消。"""
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1, 2])
    message = await repo.append_message(
        room_id=room.id, sender=RoomSender.USER, sender_id=7, content="@all 发错了"
    )
    repo.queued_item_ids[message.id] = [21, 22]

    fact = await RecallRoomMessage(repo).execute(
        room_id=room.id,
        owner_user_id=7,
        actor=OWNER,
        message_id=message.id,
        now=NOW + timedelta(seconds=10),
    )
    assert fact["cancelled_queue_item_ids"] == [21, 22]
    # 先取消房间队列项、再标记撤回（与 EditChatQueueItem.execute() 同一加锁顺序）。
    assert repo.calls == [
        "cancel_undispatched_room_queue_items",
        "recall_message",
    ]


@pytest.mark.asyncio
async def test_recall_agent_message_by_owner_and_by_itself() -> None:
    """item 130 新增的两格：owner 撤自己名下 agent 的、agent 撤自己的（都含群聊）。"""
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    recall = RecallRoomMessage(repo)

    owned = await repo.append_message(
        room_id=room.id, sender=RoomSender.AGENT, sender_id=1, content="我看好银行"
    )
    fact = await recall.execute(
        room_id=room.id,
        owner_user_id=7,
        actor=OWNER,
        message_id=owned.id,
        now=NOW + timedelta(seconds=30),
    )
    assert fact["recalled_at"] is not None
    stored = await repo.get_message(room_id=room.id, message_id=owned.id)
    assert stored.recalled_by == "human:7"
    # 正文保留（审计要能查原文），撤回只是读侧不显示
    assert stored.content == "我看好银行"

    mine = await repo.append_message(
        room_id=room.id, sender=RoomSender.AGENT, sender_id=1, content="也在看券商"
    )
    fact = await recall.execute(
        room_id=room.id,
        owner_user_id=7,
        actor=AGENT_ONE,
        message_id=mine.id,
        now=NOW + timedelta(seconds=30),
    )
    assert fact["recalled_at"] is not None
    assert (await repo.get_message(room_id=room.id, message_id=mine.id)).recalled_by == "agent:1"


@pytest.mark.asyncio
async def test_recall_rejects_not_mine() -> None:
    """不是自己的消息一律 404：别人的、别人名下 agent 的、系统的。"""
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1, 2])
    recall = RecallRoomMessage(repo)

    foreign_agent = await repo.append_message(
        room_id=room.id, sender=RoomSender.AGENT, sender_id=2, content="我也是 agent"
    )
    for actor in (
        OWNER,  # owner 7 名下没有 agent 2
        AGENT_ONE,  # agent 1 不能撤 agent 2 的
        RecallActor(user_id=9, owned_agent_ids=frozenset({1})),  # 别人名下的 agent
    ):
        with pytest.raises(NotFound) as raised:
            await recall.execute(
                room_id=room.id, owner_user_id=7, actor=actor, message_id=foreign_agent.id
            )
        assert raised.value.code == "room.message_not_found"

    somebody = await repo.append_message(
        room_id=room.id, sender=RoomSender.USER, sender_id=9, content="另一用户"
    )
    with pytest.raises(NotFound):
        await recall.execute(
            room_id=room.id, owner_user_id=7, actor=OWNER, message_id=somebody.id
        )

    system = await repo.append_message(
        room_id=room.id, sender=RoomSender.SYSTEM, sender_id=0, content="系统提示"
    )
    for actor in (OWNER, AGENT_ONE):
        with pytest.raises(NotFound):
            await recall.execute(
                room_id=room.id, owner_user_id=7, actor=actor, message_id=system.id
            )


@pytest.mark.asyncio
async def test_recall_expired_for_agent_message() -> None:
    """窗口对所有身份一视同仁：超 2 分钟谁都不能撤。"""
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    message = await repo.append_message(
        room_id=room.id, sender=RoomSender.AGENT, sender_id=1, content="过期了"
    )
    for actor in (OWNER, AGENT_ONE):
        with pytest.raises(DomainError) as raised:
            await RecallRoomMessage(repo).execute(
                room_id=room.id,
                owner_user_id=7,
                actor=actor,
                message_id=message.id,
                now=NOW + timedelta(seconds=121),
            )
        assert raised.value.code == "room.recall_expired"


@pytest.mark.asyncio
async def test_recall_is_idempotent_and_keeps_first_actor() -> None:
    """已撤回再撤一次照样成功（前端重试无副作用），recalled_by 保留第一次的操作者。"""
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    message = await repo.append_message(
        room_id=room.id, sender=RoomSender.AGENT, sender_id=1, content="说错了"
    )
    recall = RecallRoomMessage(repo)
    first = await recall.execute(
        room_id=room.id,
        owner_user_id=7,
        actor=AGENT_ONE,
        message_id=message.id,
        now=NOW + timedelta(seconds=10),
    )
    again = await recall.execute(
        room_id=room.id,
        owner_user_id=7,
        actor=OWNER,
        message_id=message.id,
        now=NOW + timedelta(seconds=30),
    )
    assert again["recalled_at"] == first["recalled_at"]
    assert (await repo.get_message(room_id=room.id, message_id=message.id)).recalled_by == "agent:1"


@pytest.mark.asyncio
async def test_recalled_reply_snapshot_keeps_recalled_flag_but_hides_content() -> None:
    """A 发一句 → B 引用 A → 撤回 A → 读 B：引用块 content 置空、recalled 为真（原文只在库里）。"""
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    send = SendRoomMessage(repo, FakeEvents())
    first = await send.execute(
        room_id=room.id, owner_user_id=7, user_id=7, content="@阿戊 这句要撤回", agent_names={1: "阿戊"}
    )
    second = await send.execute(
        room_id=room.id,
        owner_user_id=7,
        user_id=7,
        content="我引用一下",
        agent_names={1: "阿戊"},
        reply_to_id=first["message"]["id"],
    )
    # 撤回之前引用块照旧带原文
    assert second["message"]["reply_to"]["content"] == "@阿戊 这句要撤回"
    assert second["message"]["reply_to"]["recalled"] is False

    await RecallRoomMessage(repo).execute(
        room_id=room.id,
        owner_user_id=7,
        actor=OWNER,
        message_id=first["message"]["id"],
        now=NOW + timedelta(seconds=30),
    )

    listed = await ListRoomMessages(repo).execute(room_id=room.id, owner_user_id=7)
    quoting = next(item for item in listed["items"] if item["id"] == second["message"]["id"])
    assert quoting["reply_to"]["recalled"] is True
    assert quoting["reply_to"]["content"] == ""
    # 谁被引用仍可读（前端引用块头部要显示），只有正文不下发
    assert quoting["reply_to"]["id"] == first["message"]["id"]
    assert quoting["reply_to"]["sender_name"] == "我"
    # 库里原文一个字节都没少
    stored = await repo.get_message(room_id=room.id, message_id=first["message"]["id"])
    assert stored.content == "@阿戊 这句要撤回"


@pytest.mark.asyncio
async def test_members_add_remove_and_dissolve() -> None:
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1, 2])
    added = await AddRoomMembers(repo).execute(
        room_id=room.id, owner_user_id=7, agent_ids=[3], allowed_agent_ids={1, 2, 3}
    )
    assert added["agent_ids"] == [1, 2, 3]
    with pytest.raises(NotFound):
        await AddRoomMembers(repo).execute(
            room_id=room.id, owner_user_id=7, agent_ids=[9], allowed_agent_ids={1, 2, 3}
        )
    removed = await RemoveRoomMembers(repo).execute(
        room_id=room.id, owner_user_id=7, agent_ids=[3]
    )
    assert removed["agent_ids"] == [1, 2]

    renamed = await RenameRoom(repo).execute(
        room_id=room.id, owner_user_id=7, name="复盘组"
    )
    assert renamed["name"] == "复盘组"

    await DissolveRoom(repo).execute(room_id=room.id, owner_user_id=7)
    assert (await ListRooms(repo).execute(owner_user_id=7))["count"] == 0
    with pytest.raises(NotFound):
        await RenameRoom(repo).execute(room_id=99, owner_user_id=7, name="x")


@pytest.mark.asyncio
async def test_remove_last_member_is_rejected() -> None:
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    with pytest.raises(InvalidArgument):
        await RemoveRoomMembers(repo).execute(
            room_id=room.id, owner_user_id=7, agent_ids=[1]
        )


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


@pytest.mark.asyncio
async def test_append_agent_reply_rejects_non_member() -> None:
    repo = FakeRoomRepo()
    room = await repo.create_room(owner_user_id=7, name="早盘", agent_ids=[1])
    with pytest.raises(NotFound):
        await AppendRoomAgentReply(repo).execute(room_id=room.id, agent_id=2, content="hi")
