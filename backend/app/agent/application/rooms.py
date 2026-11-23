"""群聊用例（`docs/chat-ui.md` §5、`docs/agent-lifecycle.md` §7.5）。

一个房间 = owner 名下的若干 agent + 用户本人；消息是一条公共流，**@ 谁就唤醒谁**：
- 用户发言 → 落 `chat_room_message(user)`，`@阿戊` / `@all` 对命中的成员各投一条
  `human.directive`（权限 full），payload 带 `room_id` 与最近若干条消息作为上下文；
- agent 回复 → listener 回灌 `chat_room_message(agent)`，同一条流里可见；
- 未读用全局自增 `id` 当游标（不引入 `seq`），已读游标只前进。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from app.agent.application.attachments import AttachmentStore, room_scope, validate_uploads
from app.agent.application.content_guard import ensure_plain_text
from app.agent.domain.models import (
    MAX_ROOM_CHARS,
    MAX_ROOM_MEMBERS,
    PREVIEW_CHARS,
    RECALL_WINDOW_SECONDS,
    REPLY_SNAPSHOT_CHARS,
    ROOM_CONTEXT_MESSAGES,
    ChatRoom,
    RecallActor,
    RoomMessage,
    RoomSender,
    room_message_recallable,
)
from app.agent.domain.ports import RoomRepositoryPort
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import DomainError, InvalidArgument, NotFound
from app.shared.kernel.time import to_beijing_iso


class RoomBadRequest(DomainError):
    """房间相关的 400（`docs/chat-ui.md` §5 错误码表）。"""

    http_status = 400


class ReplyNotFound(RoomBadRequest):
    code = "room.reply_not_found"


class RecallExpired(RoomBadRequest):
    code = "room.recall_expired"

#: `@all` / `@所有人` 把整个房间的 agent 都叫醒
MENTION_ALL = ("all", "所有人", "全体", "全部")


def room_batch_id(room_id: int, agent_id: int, client_message_id: str) -> str:
    """群聊里每个 agent 各有一个 turn（互不影响、可各自中断）。"""
    return f"room{room_id}-{client_message_id}-{agent_id}"


#: 群聊轮 batch_id 的前缀（`room_batch_id` 生成），服务端据此把回复写回房间
ROOM_BATCH_PREFIX = "room"


def parse_room_batch_id(batch_id: str) -> tuple[int, int] | None:
    """从 `room{room_id}-{client_message_id}-{agent_id}` 里解析 `(room_id, agent_id)`。

    `client_message_id` 由前端生成，可能自带 `-`，所以房间号只取开头的数字、
    agent_id 只取末尾一段，中间整段原样还给 client_message_id（不需要它）。
    不是群聊轮（如单聊 `turn-{cmid}`）返回 `None`。
    """
    raw = (batch_id or "").strip()
    if not raw.startswith(ROOM_BATCH_PREFIX):
        return None
    rest = raw[len(ROOM_BATCH_PREFIX) :]
    head, sep, tail = rest.partition("-")
    if not sep or not head.isdigit():
        return None
    _middle, sep2, agent_part = tail.rpartition("-")
    if not sep2 or not agent_part.isdigit():
        return None
    return int(head), int(agent_part)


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


def sender_label(sender_type: str, sender_id: int, names: dict[int, str]) -> str:
    """消息在 UI 里的作者标签：user 是我，system 是系统，agent 是它的名字。"""
    if sender_type == RoomSender.USER.value:
        return "我"
    if sender_type == RoomSender.SYSTEM.value:
        return "系统"
    return names.get(sender_id) or f"agent#{sender_id}"


def _preview(content: str) -> str:
    one_line = " ".join((content or "").split())
    return one_line[:PREVIEW_CHARS]


def _room_fact(room: ChatRoom, names: dict[int, str] | None = None) -> dict:
    payload = room.to_payload()
    last = payload.get("last_message")
    if last:
        last["sender_label"] = sender_label(
            str(last.get("sender_type")), int(last.get("sender_id") or 0), names or {}
        )
    return payload


def _message_fact(message: RoomMessage, names: dict[int, str] | None = None) -> dict:
    payload = message.to_payload()
    reply = payload.get("reply_to")
    if reply:
        reply["sender_name"] = sender_label(
            str(reply.get("sender")), int(reply.get("sender_id") or 0), names or {}
        )
        # 引用块只要单行摘要，太长会把列表撑爆
        reply["content"] = " ".join(str(reply.get("content") or "").split())[
            :REPLY_SNAPSHOT_CHARS
        ]
    return payload


def _context_line(message: RoomMessage, names: dict[int, str], *, self_id: int) -> dict:
    who = "用户" if message.sender is RoomSender.USER else names.get(
        message.sender_id, f"agent#{message.sender_id}"
    )
    return {
        "who": who,
        "you": message.sender is RoomSender.AGENT and message.sender_id == self_id,
        "content": message.content,
    }


async def _load_room(repo: RoomRepositoryPort, *, room_id: int, owner_user_id: int) -> ChatRoom:
    room = await repo.get_room(room_id=room_id)
    if room is None or room.owner_user_id != owner_user_id:
        # 别人的房间也回 404，防枚举
        raise NotFound("房间不存在", code="room.not_found")
    return room


def _validate_agents(agent_ids: list[int], allowed_agent_ids: set[int]) -> list[int]:
    members = list(dict.fromkeys(int(a) for a in agent_ids or []))
    outsiders = [a for a in members if a not in allowed_agent_ids]
    if outsiders:
        raise NotFound(f"agent 不存在：{outsiders}", code="room.agent_not_found")
    return members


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
        agent_names: dict[int, str] | None = None,
    ) -> dict:
        title = (name or "").strip()
        if not title:
            raise InvalidArgument("房间名不能为空")
        members = _validate_agents(agent_ids, allowed_agent_ids)
        if not members:
            raise InvalidArgument("至少要拉一个 agent 进房间")
        if len(members) > MAX_ROOM_MEMBERS:
            raise InvalidArgument(f"一个房间最多 {MAX_ROOM_MEMBERS} 个 agent")
        room = await self.repo.create_room(
            owner_user_id=owner_user_id, name=title, agent_ids=members
        )
        return _room_fact(room, agent_names)


class ListRooms:
    """会话列表：带未读数与最后一条消息摘要（`chat-ui.md` §2.4）。"""

    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        owner_user_id: int,
        with_preview: bool = True,
        agent_names: dict[int, str] | None = None,
    ) -> dict:
        rooms = await self.repo.list_rooms(
            owner_user_id=owner_user_id, with_preview=with_preview
        )
        names = agent_names or {}
        items = [_room_fact(room, names) for room in rooms]
        # 有消息的按最后消息时间倒序，没消息的按创建时间倒序垫底
        items.sort(
            key=lambda r: (r.get("last_message_at") or "", r.get("created_at") or ""),
            reverse=True,
        )
        return {
            "items": items,
            "count": len(items),
            "total_unread": sum(int(item.get("unread") or 0) for item in items),
        }


class GetRoom:
    """房间详情：房主 + 成员（名字 / 引擎 / 在线 / 可达），群头用。"""

    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self, *, room_id: int, owner_user_id: int, agent_names: dict[int, str] | None = None
    ) -> dict:
        room = await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
        return _room_fact(room, agent_names)


class RenameRoom:
    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        room_id: int,
        owner_user_id: int,
        name: str,
        agent_names: dict[int, str] | None = None,
    ) -> dict:
        title = (name or "").strip()
        if not title:
            raise InvalidArgument("房间名不能为空")
        if len(title) > 64:
            raise InvalidArgument("房间名最多 64 字")
        await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
        await self.repo.update_room(room_id=room_id, name=title)
        room = await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
        return _room_fact(room, agent_names)


class DissolveRoom:
    """解散 = 软删（`archived_at`），历史消息保留可审计。"""

    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(self, *, room_id: int, owner_user_id: int) -> dict:
        await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
        await self.repo.update_room(room_id=room_id, archived_at=datetime.now(UTC))
        return {"room_id": room_id, "archived": True}


class AddRoomMembers:
    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        room_id: int,
        owner_user_id: int,
        agent_ids: list[int],
        allowed_agent_ids: set[int],
        agent_names: dict[int, str] | None = None,
    ) -> dict:
        room = await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
        members = _validate_agents(agent_ids, allowed_agent_ids)
        merged = list(dict.fromkeys([*room.agent_ids, *members]))
        if len(merged) > MAX_ROOM_MEMBERS:
            raise InvalidArgument(f"一个房间最多 {MAX_ROOM_MEMBERS} 个 agent")
        await self.repo.add_members(room_id=room_id, agent_ids=members)
        room = await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
        return _room_fact(room, agent_names)


class RemoveRoomMembers:
    """移除成员：只影响之后的唤醒，历史消息与引用不受影响。"""

    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        room_id: int,
        owner_user_id: int,
        agent_ids: list[int],
        agent_names: dict[int, str] | None = None,
    ) -> dict:
        room = await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
        drop = [a for a in dict.fromkeys(int(x) for x in agent_ids or []) if a in room.agent_ids]
        if not drop:
            raise NotFound("成员不在房间里", code="room.agent_not_found")
        if len(room.agent_ids) - len(drop) < 1:
            raise InvalidArgument("房间至少要留一个 agent")
        await self.repo.remove_members(room_id=room_id, agent_ids=drop)
        room = await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
        return _room_fact(room, agent_names)


class ListRoomMessages:
    """消息流：首次进房取最近 N 条，`before_id` 向上翻页，`after_id` 增量拉取。"""

    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        room_id: int,
        owner_user_id: int,
        after_id: int | None = None,
        before_id: int | None = None,
        limit: int = 50,
        agent_names: dict[int, str] | None = None,
    ) -> dict:
        if limit < 1 or limit > 200:
            raise InvalidArgument("limit 必须在 1..200")
        room = await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
        # 多取一条用来判断「还有更早的」
        items = await self.repo.list_messages(
            room_id=room_id, after_id=after_id, before_id=before_id, limit=limit + 1
        )
        has_more = len(items) > limit
        items = items[-limit:] if has_more else items
        names = agent_names or {}
        return {
            "items": [_message_fact(m, names) for m in items],
            "count": len(items),
            "has_more": has_more,
            # 前端拿这个快照去画「N 条新消息」分隔线，再调 /read 推进游标
            "last_read_seq": room.owner_last_read_seq,
            "unread": sum(
                1
                for m in items
                if m.id > room.owner_last_read_seq
                and m.sender is not RoomSender.USER
                and m.recalled_at is None
            ),
        }


class MarkRoomRead:
    """已读：推进游标到给定 id（只前进不后退，重复调用幂等）。"""

    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(self, *, room_id: int, owner_user_id: int, last_read_id: int) -> dict:
        room = await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
        target = max(int(last_read_id or 0), int(room.owner_last_read_seq or 0))
        await self.repo.set_read_cursor(room_id=room_id, seq=target)
        return {"room_id": room_id, "owner_last_read_seq": target, "unread": 0}


class SendRoomMessage:
    """用户发言：落库 + 按 @ 唤醒命中的 agent（每个 agent 一个独立 turn）。"""

    def __init__(
        self,
        repo: RoomRepositoryPort,
        events: PublishEvent,
        store: AttachmentStore | None = None,
    ) -> None:
        self.repo = repo
        self.events = events
        self.store = store or AttachmentStore()

    async def execute(
        self,
        *,
        room_id: int,
        owner_user_id: int,
        user_id: int,
        content: str,
        client_message_id: str | None = None,
        agent_names: dict[int, str] | None = None,
        reply_to_id: int | None = None,
        attachments: list[dict] | None = None,
    ) -> dict:
        text = (content or "").strip()
        if not text:
            # 只发附件（图片 / 文件）是允许的，正文用占位符落库，方便列表摘要与上下文
            if not attachments:
                raise InvalidArgument("消息不能为空")
            text = "[附件]"
        ensure_plain_text(text, field="房间消息")
        if len(text) > MAX_ROOM_CHARS:
            raise InvalidArgument(f"房间消息超过 {MAX_ROOM_CHARS} 字")
        room = await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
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
                existing = await self._with_attachments(existing)
                return {
                    "room": _room_fact(room, names),
                    "message": _message_fact(existing, names),
                    "targets": [
                        a for a in parse_mentions(existing.content, names) if a in room.agent_ids
                    ],
                    "woken_agents": [],
                    "deduped": True,
                }
        if reply_to_id is not None:
            quoted = await self.repo.get_message(room_id=room_id, message_id=int(reply_to_id))
            if quoted is None:
                raise ReplyNotFound("引用的消息不存在")

        targets = [a for a in parse_mentions(text, names) if a in room.agent_ids]
        message = await self.repo.append_message(
            room_id=room_id,
            sender=RoomSender.USER,
            sender_id=user_id,
            content=text,
            meta={"client_message_id": client_message_id},
            dedupe_key=dedupe_key,
            reply_to_id=int(reply_to_id) if reply_to_id is not None else None,
            mentions=targets,
        )
        await self.repo.touch_room(
            room_id=room_id, message_id=message.id, preview=_preview(text)
        )
        # 引用的快照要立刻回填，否则回执里看不到引用块
        if reply_to_id is not None:
            message = (
                await self.repo.get_message(room_id=room_id, message_id=message.id)
            ) or message
        if attachments:
            files = await self.repo.add_attachments(
                message_id=message.id,
                items=validate_uploads(
                    scope=room_scope(room_id), uploads=list(attachments), store=self.store
                ),
            )
            message = replace(message, attachments=files)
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
            "room": _room_fact(room, names),
            "message": _message_fact(message, names),
            "targets": targets,
            "woken_agents": sorted(set(woken)),
            "deduped": False,
        }

    async def _with_attachments(self, message: RoomMessage) -> RoomMessage:
        files = await self.repo.message_attachments(message_ids=[message.id])
        return replace(message, attachments=files.get(message.id, []))


class RecallRoomMessage:
    """撤回（`docs/chat-ui.md` §4.4）：自己发的 / 自己名下 agent 发的消息，2 分钟内可撤。

    - 正文**保留**做审计，只打 `recalled_at / recalled_by / recalled_reason`；
    - 已撤回的重复调用**幂等**（返回首次的 `recalled_at`，不覆盖首个操作者）；
    - 越权与不存在同一个答案（404 `room.message_not_found`），不拿 id 探别人房间。
    """

    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        room_id: int,
        owner_user_id: int,
        actor: RecallActor,
        message_id: int,
        now: datetime | None = None,
    ) -> dict:
        await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
        message = await self.repo.get_message(room_id=room_id, message_id=message_id)
        if message is None or not room_message_recallable(message, actor):
            raise NotFound("消息不存在", code="room.message_not_found")
        if message.recalled_at is not None:
            return {"message_id": message_id, "recalled_at": to_beijing_iso(message.recalled_at)}
        moment = now or datetime.now(UTC)
        if message.created_at is not None:
            age = (moment - message.created_at).total_seconds()
            if age > RECALL_WINDOW_SECONDS:
                raise RecallExpired(f"超过 {RECALL_WINDOW_SECONDS} 秒的消息不能撤回")
        await self.repo.recall_message(
            room_id=room_id, message_id=message_id, at=moment, recalled_by=actor.audit_label
        )
        return {"message_id": message_id, "recalled_at": to_beijing_iso(moment)}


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
        # 先校验再截断：截断可能把一个控制字符序列切成两半，错误更难定位
        ensure_plain_text(text)
        if len(text) > MAX_ROOM_CHARS:
            text = text[:MAX_ROOM_CHARS]
        room = await self.repo.get_room(room_id=room_id)
        if room is None or room.archived_at is not None:
            raise NotFound("房间不存在", code="room.not_found")
        if agent_id not in room.agent_ids:
            raise NotFound("房间不存在", code="room.not_found")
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
        await self.repo.touch_room(
            room_id=room_id, message_id=message.id, preview=_preview(text)
        )
        return {"message": message.to_payload(), "deduped": False}
