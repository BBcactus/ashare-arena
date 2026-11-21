"""群聊用例（`docs/agent-lifecycle.md` §7.5）。

一个房间 = owner 名下的若干 agent + 用户本人；消息是一条公共流，**@ 谁就唤醒谁**：
- 用户发言 → 落 `chat_room_message(user)`；
- 消息里 `@阿戊` / `@all` → 对命中的成员各投一条 `human.directive`（权限 full），
  payload 带 `room_id` 与最近若干条消息作为上下文（listener 原样注入 prompt）；
- agent 回复 → listener 回灌 `chat_room_message(agent)`，同一条流里可见。
"""
from __future__ import annotations

from app.agent.domain.models import (
    MAX_ROOM_CHARS,
    MAX_ROOM_MEMBERS,
    ROOM_CONTEXT_MESSAGES,
    ChatRoom,
    RoomMessage,
    RoomSender,
)
from app.agent.domain.ports import RoomRepositoryPort
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import InvalidArgument, NotFound

#: `@all` / `@所有人` 把整个房间的 agent 都叫醒
MENTION_ALL = ("all", "所有人", "全体", "全部")


def room_batch_id(room_id: int, agent_id: int, client_message_id: str) -> str:
    """群聊里每个 agent 各有一个 turn（互不影响、可各自中断）。"""
    return f"room{room_id}-{client_message_id}-{agent_id}"


def parse_mentions(text: str, agent_names: dict[int, str]) -> list[int]:
    """解析 @ 提及：`@all` 全房，否则按 agent 名最长匹配。

    名字按长度降序匹配并占用区间，避免「阿戊」把「@阿戊2」吃掉一半。
    """
    lowered = (text or "").lower()
    if not lowered:
        return []
    for alias in MENTION_ALL:
        if f"@{alias}" in lowered:
            return sorted(agent_names)
    taken: list[tuple[int, int]] = []
    hits: list[int] = []
    for agent_id, name in sorted(agent_names.items(), key=lambda kv: -len(kv[1] or "")):
        needle = f"@{name}".lower()
        if not name or needle not in lowered:
            continue
        start = lowered.find(needle)
        while start != -1:
            end = start + len(needle)
            if not any(start < t_end and t_start < end for t_start, t_end in taken):
                taken.append((start, end))
                hits.append(agent_id)
                break
            start = lowered.find(needle, start + 1)
    return sorted(hits)


def _room_fact(room: ChatRoom) -> dict:
    return room.to_payload()


def _context_line(message: RoomMessage, names: dict[int, str], *, self_id: int) -> dict:
    who = "用户" if message.sender is RoomSender.USER else names.get(
        message.sender_id, f"agent#{message.sender_id}"
    )
    return {
        "who": who,
        "you": message.sender is RoomSender.AGENT and message.sender_id == self_id,
        "content": message.content,
    }


class CreateRoom:
    """建房间：成员只能是 owner 自己的 agent（越权一律 404，防枚举）。"""

    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        owner_user_id: int,
        name: str,
        agent_ids: list[int],
        allowed_agent_ids: set[int],
    ) -> dict:
        title = (name or "").strip()
        if not title:
            raise InvalidArgument("房间名不能为空")
        members = list(dict.fromkeys(int(a) for a in agent_ids or []))
        if not members:
            raise InvalidArgument("至少要拉一个 agent 进房间")
        if len(members) > MAX_ROOM_MEMBERS:
            raise InvalidArgument(f"一个房间最多 {MAX_ROOM_MEMBERS} 个 agent")
        outsiders = [a for a in members if a not in allowed_agent_ids]
        if outsiders:
            raise NotFound(f"agent 不存在：{outsiders}", code="room.agent_not_found")
        room = await self.repo.create_room(
            owner_user_id=owner_user_id, name=title, agent_ids=members
        )
        return _room_fact(room)


class ListRooms:
    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(self, *, owner_user_id: int) -> dict:
        rooms = await self.repo.list_rooms(owner_user_id=owner_user_id)
        return {"items": [_room_fact(room) for room in rooms], "count": len(rooms)}


class ListRoomMessages:
    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self, *, room_id: int, owner_user_id: int, after_id: int | None = None, limit: int = 50
    ) -> dict:
        if limit < 1 or limit > 200:
            raise InvalidArgument("limit 必须在 1..200")
        room = await self.repo.get_room(room_id=room_id)
        if room is None or room.owner_user_id != owner_user_id:
            raise NotFound("房间不存在", code="room.not_found")
        items = await self.repo.list_messages(room_id=room_id, after_id=after_id, limit=limit)
        return {"items": [m.to_payload() for m in items], "count": len(items)}


class SendRoomMessage:
    """用户发言：落库 + 按 @ 唤醒命中的 agent（每个 agent 一个独立 turn）。"""

    def __init__(self, repo: RoomRepositoryPort, events: PublishEvent) -> None:
        self.repo = repo
        self.events = events

    async def execute(
        self,
        *,
        room_id: int,
        owner_user_id: int,
        user_id: int,
        content: str,
        client_message_id: str | None = None,
        agent_names: dict[int, str] | None = None,
    ) -> dict:
        text = (content or "").strip()
        if not text:
            raise InvalidArgument("消息不能为空")
        if len(text) > MAX_ROOM_CHARS:
            raise InvalidArgument(f"房间消息超过 {MAX_ROOM_CHARS} 字")
        room = await self.repo.get_room(room_id=room_id)
        if room is None or room.owner_user_id != owner_user_id:
            raise NotFound("房间不存在", code="room.not_found")
        if client_message_id is not None and not client_message_id.strip():
            raise InvalidArgument("client_message_id 不能为空字符串")

        names = {a: (agent_names or {}).get(a, f"agent#{a}") for a in room.agent_ids}
        dedupe_key = f"room-user:{client_message_id}" if client_message_id else None
        # 同一条 client_message_id 重发（网络重试 / 双击）：不回显新消息、不重复唤醒
        if dedupe_key:
            existing = await self.repo.find_message_by_dedupe(
                room_id=room_id, dedupe_key=dedupe_key
            )
            if existing is not None:
                return {
                    "room": _room_fact(room),
                    "message": existing.to_payload(),
                    "targets": [
                        a for a in parse_mentions(existing.content, names) if a in room.agent_ids
                    ],
                    "woken_agents": [],
                    "deduped": True,
                }
        message = await self.repo.append_message(
            room_id=room_id,
            sender=RoomSender.USER,
            sender_id=user_id,
            content=text,
            meta={"client_message_id": client_message_id},
            dedupe_key=dedupe_key,
        )
        targets = [a for a in parse_mentions(text, names) if a in room.agent_ids]
        recent = await self.repo.recent_messages(
            room_id=room_id, limit=ROOM_CONTEXT_MESSAGES
        )
        woken: list[int] = []
        for agent_id in targets:
            receipt = await self.events.execute(
                NewEvent(
                    type="human.directive",
                    subject_type="agent",
                    subject_id=str(agent_id),
                    payload={
                        "target_agent_id": agent_id,
                        "room_id": room_id,
                        "room_name": room.name,
                        "members": [names[a] for a in room.agent_ids],
                        "message_id": message.id,
                        "content": text,
                        # 群聊上下文：谁说的、说了什么；`you=true` 标记自己的发言
                        "room_context": [
                            _context_line(item, names, self_id=agent_id) for item in recent
                        ],
                        "batch_id": (
                            room_batch_id(room_id, agent_id, client_message_id)
                            if client_message_id
                            else None
                        ),
                        "client_message_id": client_message_id,
                    },
                    dedupe_key=f"room-directive:{message.id}:{agent_id}",
                    origin="human:room",
                    trace_id=None,
                )
            )
            woken.extend(receipt.woken_agents)
        return {
            "room": _room_fact(room),
            "message": message.to_payload(),
            "targets": targets,
            "woken_agents": sorted(set(woken)),
            "deduped": False,
        }


class AppendRoomAgentReply:
    """agent 回灌：listener 跑完一轮后把回复写回房间（同一条流里，用户可见）。"""

    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        room_id: int,
        agent_id: int,
        content: str,
        batch_id: str | None = None,
    ) -> dict:
        text = (content or "").strip()
        if not text:
            raise InvalidArgument("回复不能为空")
        if len(text) > MAX_ROOM_CHARS:
            text = text[:MAX_ROOM_CHARS]
        dedupe_key = f"room-agent:{batch_id}" if batch_id else None
        # 同一轮重复回灌（listener 重试）只留一条
        if dedupe_key:
            existing = await self.repo.find_message_by_dedupe(
                room_id=room_id, dedupe_key=dedupe_key
            )
            if existing is not None:
                return {"message": existing.to_payload(), "deduped": True}
        message = await self.repo.append_message(
            room_id=room_id,
            sender=RoomSender.AGENT,
            sender_id=agent_id,
            content=text,
            batch_id=batch_id,
            dedupe_key=dedupe_key,
        )
        return {"message": message.to_payload(), "deduped": False}
