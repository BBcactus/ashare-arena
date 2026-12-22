"""群聊用例（`docs/chat-ui.md` §5、`docs/agent-lifecycle.md` §7.5）。

一个房间 = owner 名下的若干 agent + 用户本人；消息是一条公共流，**@ 谁就唤醒谁**：
- 用户发言 → 落 `chat_room_message(user)`，`@阿戊` / `@all` 对命中的成员各投一条
  `human.directive`（权限 full），payload 带 `room_id` 与最近若干条消息作为上下文；
- agent 回复 → listener 回灌 `chat_room_message(agent)`，同一条流里可见；
- 未读用全局自增 `id` 当游标（不引入 `seq`），已读游标只前进。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

from app.agent.application.attachments import (
    AttachmentStore,
    lock_upload_keys,
    room_scope,
    validate_uploads,
)
from app.agent.application.chat import checked_origin
from app.agent.application.content_guard import ensure_plain_text
from app.agent.domain.chat_queue import (
    ChatQueueItem,
    ChatQueueMode,
    ChatQueueScope,
    ChatQueueStatus,
    room_idempotency_key,
)
from app.agent.domain.models import (
    DIGEST_WINDOW_CHOICES,
    DIGEST_WINDOW_SECONDS,
    MAX_ROOM_MEMBERS,
    PREVIEW_CHARS,
    RECALL_WINDOW_SECONDS,
    REPLY_MODE_DIGEST,
    REPLY_MODES,
    REPLY_SNAPSHOT_CHARS,
    ROOM_CONTEXT_MESSAGES,
    ROOM_DIGEST_ACTIVITY,
    ROOM_NOOP_ACTIVITY,
    ChatRoom,
    RecallActor,
    RoomMessage,
    RoomSender,
    room_message_recallable,
)
from app.agent.domain.ports import ChatQueueRepositoryPort, RoomRepositoryPort
from app.core.config import settings
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent
from app.shared.events.domain.ports import AgentDirectoryPort
from app.shared.kernel.errors import (
    DomainError,
    Forbidden,
    InvalidArgument,
    NotFound,
    RateLimited,
)
from app.shared.kernel.time import to_beijing_iso
from app.shared.kernel.uuid_values import optional_uuid


class RoomBadRequest(DomainError):
    """房间相关的 400（`docs/chat-ui.md` §5 错误码表）。"""

    http_status = 400


class ReplyNotFound(RoomBadRequest):
    code = "room.reply_not_found"


class RecallExpired(RoomBadRequest):
    code = "room.recall_expired"


class ReplyModeInvalid(RoomBadRequest):
    code = "room.reply_mode_invalid"


#: `@all` / `@所有人` 把整个房间的 agent 都叫醒
MENTION_ALL = ("all", "所有人", "全体", "全部")

#: digest 模式的事件类型（注册在 `app/shared/events/domain/catalog.py`，P2）
ROOM_DIGEST_TYPE = "room.digest"
#: 摘要正文最多带几条消息（够看出「在聊什么」，又不至于把窗口撑成全文）
DIGEST_SUMMARY_MESSAGES = 5
#: 摘要里单条消息最多多少字
DIGEST_SUMMARY_CHARS = 40
#: 一次投递最多认多少个摘要接收方（每个房间最多 8 个成员，这里只是防御上限）
MAX_DIGEST_TARGETS = MAX_ROOM_MEMBERS

#: agent 回帖产生的事件（注册在 `catalog.py`）：没 @ 人 → `room.message`（只落库），
#: @ 了房内其他成员 → 逐人 `room.mention`（P0 定向唤醒）。
ROOM_MESSAGE_TYPE = "room.message"
ROOM_MENTION_TYPE = "room.mention"
#: 社交配额窗口：每 agent 每房间每小时的 `room.mention` 条数（配置见
#: `settings.room_mentions_per_hour`，这里是文档口径的唯一出处）
ROOM_MENTION_WINDOW_HOURS = 1


async def room_mentions_used(
    events: PublishEvent, *, room_id: int, agent_id: UUID, now: datetime
) -> int:
    """窗口内（最近 1 小时）这个 agent 在这个房间已经发了几条 `room.mention`。

    按代理人和房间双维计数：只按 agent 会串房（A 房的额度吃掉 B 房），只按房间会
    把同一房间里所有人的额度混成一份。
    """
    return await events.store.count_events(
        types=[ROOM_MENTION_TYPE],
        origin=f"agent:{agent_id}",
        since=now - timedelta(hours=ROOM_MENTION_WINDOW_HOURS),
        room_id=room_id,
    )


def room_mention_limit() -> int:
    """社交配额上限；`<= 0` 表示不限（排障用，不建议常开）。"""
    return settings.room_mentions_per_hour


async def publish_room_mentions(
    events: PublishEvent,
    *,
    room: ChatRoom,
    message: RoomMessage,
    from_agent_id: UUID,
    targets: list[UUID],
    content: str,
    now: datetime,
    members: Sequence[str] = (),
    from_agent_name: str = "",
    commit: bool = True,
) -> tuple[list[UUID], list[UUID]]:
    """逐人投 `room.mention`（P0 定向），返回 `(已投递, 撞配额被跳过)`。

    为什么一人一条而不是一条多目标：`matching.targeted_away` 只认单一
    `payload.target_agent_id`，多目标事件会被投给整房（等于广播）。`to_agent_ids`
    仍写全量，读侧一眼能看到这一句 @ 了谁。

    `members` / `from_agent_name`：被 @ 的那个 agent 醒来后要靠 prompt 里的房间语境
    决定「要不要 @ 回去」，所以 payload 必须自带成员显示名与发送者名字——只给 UUID
    它没法把 `@小北` 和 `beta` 对上（room_system_prompt，设计 §3.3）。

    配额是这条链路上**唯一**的限流：`room.mention` 是 P0，静默时段 / 唤醒笔数 /
    token 三闸都不拦它（见 `publish.py` 的 P0 分支）。撞配额时静默丢弃并回报给调用方，
    不抛错——回帖本身已经落库，不能因为配额把整轮回复判红。
    """
    if not targets:
        return [], []
    limit = room_mention_limit()
    used = await room_mentions_used(
        events, room_id=room.id, agent_id=from_agent_id, now=now
    ) if limit > 0 else 0
    delivered: list[UUID] = []
    skipped: list[UUID] = []
    for target in targets:
        if limit > 0 and used >= limit:
            skipped.append(target)
            continue
        await events.execute(
            NewEvent(
                type=ROOM_MENTION_TYPE,
                subject_type="room",
                subject_id=str(room.id),
                payload={
                    # 定向：只投给被 @ 的这一个 agent
                    "target_agent_id": target,
                    "room_id": room.id,
                    "room_name": room.name,
                    "message_id": message.id,
                    # 房间语境：成员显示名 + 发送者名字（prompt 的 room 段据此列出房里都有谁）
                    "members": list(members),
                    "from_agent_id": from_agent_id,
                    "from_agent_name": from_agent_name,
                    "to_agent_ids": list(targets),
                    "content": content,
                    # 被 @ 的人回复时原样带回：turns 据此找回房间，且同一条 @ 的回复
                    # 只有一个 batch（重投幂等）。解析口径同 `parse_room_batch_id`。
                    "batch_id": room_batch_id(room.id, target, f"mention{message.id}"),
                },
                dedupe_key=f"room-mention:{message.id}:{target}",
                origin=f"agent:{from_agent_id}",
            ),
            now=now,
            commit=commit,
        )
        delivered.append(target)
        if limit > 0:
            # 本批里后续每投一条也占额度，不重新查库（同一次调用内刚发的事件
            # 在部分存储实现里可能还没进计数）
            used += 1
    return delivered, skipped


async def member_names(
    directory: AgentDirectoryPort | None, room: ChatRoom
) -> dict[UUID, str]:
    """房内成员名（`@名字` 解析用）：拿不到名字就退回 `agent#{id}`，不会误 @ 到人。"""
    names = {agent_id: f"agent#{agent_id}" for agent_id in room.agent_ids}
    if directory is None or not room.agent_ids:
        return names
    found = await directory.get_many(list(room.agent_ids))
    names.update({agent_id: info.name for agent_id, info in found.items()})
    return names


def room_batch_id(room_id: int, agent_id: UUID, client_message_id: str) -> str:
    """群聊里每个 agent 各有一个 turn（互不影响、可各自中断）。"""
    return f"room{room_id}-{client_message_id}-{agent_id}"


def digest_window(now: datetime, window_seconds: int = DIGEST_WINDOW_SECONDS) -> int:
    """digest 桶号（epoch 对齐，稳定可复现）。档位由房间配置传入。"""
    return int(now.timestamp()) // window_seconds


def room_digest_batch_id(room_id: int, agent_id: UUID, window: int) -> str:
    """digest 唤醒的 batch_id：同一 agent 在同一房间同一 10 分钟桶里只有一个。

    agent 回灌时把它原样带回来，`AppendRoomAgentReply` 用
    `room-agent:{agent_id}:{batch_id}` 幂等——所以「同 agent 对同 thread 10 分钟内
    最多回复 1 次」是数据库约束保证的，不靠提示词。
    """
    return f"room{room_id}-digest{window}-{agent_id}"


def is_all_mention(text: str) -> bool:
    """文本里是否出现了 `@all` 一类「叫醒全房」的写法（与 `parse_mentions` 同口径）。"""
    lowered = (text or "").lower()
    return any(f"@{alias}" in lowered for alias in MENTION_ALL)



#: 群聊轮 batch_id 的前缀（`room_batch_id` 生成），服务端据此把回复写回房间
ROOM_BATCH_PREFIX = "room"

#: batch 中间段的结构化前缀：`mention{message_id}`（agentA @ agentB）、
#: `digest{window}`（摘要唤醒）。不带这两种前缀的中间段就是前端生成的
#: `client_message_id`（人 @ agent）。
MENTION_BATCH_PREFIX = "mention"
DIGEST_BATCH_PREFIX = "digest"


#: 房间号来自 `chat_room.id`（bigint）：解析时按 int64 上界挡掉溢出值。
_MAX_ROOM_ID = 2**63 - 1


def _split_room_batch_id(batch_id: str) -> tuple[int, str, UUID] | None:
    """把 `room{room_id}-{middle}-{agent_id}` 拆成 `(room_id, middle, agent_id)`。

    房间号只取开头的数字、agent_id 只取末尾 UUID，中间整段原样返回（可能自带 `-`）。
    `parse_room_batch_id` 与回复引用解析共用这一个拆解口径，避免两处漂移。
    房号必须是 ASCII 十进制（评审 F3）：全角/上标等 Unicode「数字」也能过
    `isdigit()`，但 `int()` 要么抛 `ValueError`（上标 → 500）要么悄悄变成另一个房号
    （全角）；超长/超 int64 的数字头同样按非法 batch 处理，不让它进 DB 查询。
    """
    raw = (batch_id or "").strip()
    if not raw.startswith(ROOM_BATCH_PREFIX):
        return None
    rest = raw[len(ROOM_BATCH_PREFIX) :]
    head, sep, tail = rest.partition("-")
    if not sep or not head.isascii() or not head.isdigit():
        return None
    if len(head) > 19:
        return None
    room_id = int(head)
    if room_id > _MAX_ROOM_ID:
        return None
    agent_part = optional_uuid(tail[-36:])
    if len(tail) < 37 or tail[-37] != "-" or agent_part is None:
        return None
    return room_id, tail[:-37], agent_part


def normalize_room_batch_id(batch_id: str) -> str:
    """batch 的规范形式（评审 F4）：去首尾空白；群聊格式重建为 `room{房号}-{中间段}-{小写 UUID}`。

    归属校验与去重键共用这一份规范化结果：同一轮唤醒 batch 的合法变体（UUID 大小写、
    前后空白）落到同一个去重槽位，「同轮重试只留一条」不被字符串变体破坏。
    解析不出的 batch（非群聊格式）只做 strip —— 仍由 `(agent_id, batch)` 去重键跨 agent
    隔离，不改变旧行为。
    """
    raw = (batch_id or "").strip()
    parsed = _split_room_batch_id(raw)
    if parsed is None:
        return raw
    room_id, middle, agent_id = parsed
    return f"{ROOM_BATCH_PREFIX}{room_id}-{middle}-{agent_id}"


def parse_room_batch_id(batch_id: str) -> tuple[int, UUID] | None:
    """从 `room{room_id}-{client_message_id}-{agent_id}` 里解析 `(room_id, agent_id)`。

    `client_message_id` 由前端生成，可能自带 `-`，所以房间号只取开头的数字、
    agent_id 只取末尾一段，中间整段原样还给 client_message_id（不需要它）。
    不是群聊轮（如单聊 `turn-{cmid}`）返回 `None`。
    """
    parsed = _split_room_batch_id(batch_id)
    if parsed is None:
        return None
    room_id, _middle, agent_id = parsed
    return room_id, agent_id


def room_batch_source(batch_id: str) -> tuple[str, int | str] | None:
    """batch 的唤醒来源：`("mention", message_id)` 或 `("client", client_message_id)`。

    用于 agent 回复自动引用唤醒它的那条源消息：
    - agentA @ agentB：`room{room_id}-mention{message_id}-{agentB_id}`，源消息 id 直接编码；
    - 人 @ agent：`room{room_id}-{client_message_id}-{agent_id}`，源消息的 dedupe_key
      是 `room-user:{client_message_id}`；
    - digest 唤醒没有单一源消息 → `None`（不引用）。
    无效 batch、空中间段同样返回 `None`。
    """
    parsed = _split_room_batch_id(batch_id)
    if parsed is None:
        return None
    _room_id, middle, _agent_id = parsed
    if not middle:
        return None
    if middle.startswith(MENTION_BATCH_PREFIX):
        suffix = middle[len(MENTION_BATCH_PREFIX) :]
        if suffix.isdigit():
            return "mention", int(suffix)
    if middle.startswith(DIGEST_BATCH_PREFIX):
        suffix = middle[len(DIGEST_BATCH_PREFIX) :]
        if suffix.isdigit():
            return None
    return "client", middle


def _resolve_targets(
    text: str,
    names: dict[UUID, str],
    member_ids: list[UUID],
    target_agent_ids: list[UUID] | None,
) -> list[UUID]:
    """本轮要唤醒的 agent：给了 UUID 就按 UUID（外部通道的结构化 @），否则解析正文。

    传入的 UUID 不在房间里就丢弃——外部通道的映射结果不能成为「越房投递」的入口。
    """
    if target_agent_ids is not None:
        members = set(member_ids)
        resolved: list[UUID] = []
        for agent_id in target_agent_ids:
            if agent_id in members and agent_id not in resolved:
                resolved.append(agent_id)
        return resolved
    return [a for a in parse_mentions(text, names) if a in member_ids]


def parse_mentions(text: str, agent_names: dict[UUID, str]) -> list[UUID]:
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
    hits: list[UUID] = []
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


def sender_label(sender_type: str, sender_id: UUID | None, names: dict[UUID, str]) -> str:
    """消息在 UI 里的作者标签：user 是我，system 是系统，agent 是它的名字。"""
    if sender_type == RoomSender.USER.value:
        return "我"
    if sender_type == RoomSender.SYSTEM.value:
        return "系统"
    return names.get(sender_id) or f"agent#{sender_id}"


def _preview(content: str) -> str:
    one_line = " ".join((content or "").split())
    return one_line[:PREVIEW_CHARS]


def _room_fact(room: ChatRoom, names: dict[UUID, str] | None = None) -> dict:
    payload = room.to_payload()
    last = payload.get("last_message")
    if last:
        last["sender_label"] = sender_label(
            str(last.get("sender_type")), optional_uuid(last.get("sender_id")), names or {}
        )
    return payload


def _message_fact(message: RoomMessage, names: dict[UUID, str] | None = None) -> dict:
    payload = message.to_payload()
    reply = payload.get("reply_to")
    if reply:
        reply["sender_name"] = sender_label(
            str(reply.get("sender")), optional_uuid(reply.get("sender_id")), names or {}
        )
        # 引用块只要单行摘要，太长会把列表撑爆
        reply["content"] = " ".join(str(reply.get("content") or "").split())[
            :REPLY_SNAPSHOT_CHARS
        ]
    return payload


def _context_line(message: RoomMessage, names: dict[UUID, str], *, self_id: int) -> dict:
    who = "用户" if message.sender is RoomSender.USER else names.get(
        message.sender_id, f"agent#{message.sender_id}"
    )
    return {
        "who": who,
        "you": message.sender is RoomSender.AGENT and message.sender_id == self_id,
        "content": message.content,
    }


def _digest_summary(recent: list[RoomMessage], names: dict[UUID, str]) -> str:
    """把窗口里最近几条消息压成一句摘要（`room.digest` 的正文）。

    digest 要的是「在聊什么」，不是全文：每条 40 字、最多 5 条，一行到底。完整上下文
    仍在 payload 的 `room_context` 里，agent 想看细节可以自己翻。
    """
    tail = recent[-DIGEST_SUMMARY_MESSAGES:]
    parts = [
        f"{sender_label(item.sender.value, item.sender_id, names)}: "
        f"{' '.join((item.content or '').split())[:DIGEST_SUMMARY_CHARS]}"
        for item in tail
    ]
    if not parts:
        return "（窗口内没有可摘要的消息）"
    return f"{len(tail)} 条新消息 —— " + " / ".join(parts)


async def _load_room(repo: RoomRepositoryPort, *, room_id: int, owner_user_id: UUID) -> ChatRoom:
    room = await repo.get_room(room_id=room_id)
    if room is None or room.owner_user_id != owner_user_id:
        # 别人的房间也回 404，防枚举
        raise NotFound("房间不存在", code="room.not_found")
    return room


def _validate_agents(agent_ids: list[UUID], allowed_agent_ids: set[UUID]) -> list[UUID]:
    members = list(dict.fromkeys(agent_ids or []))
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
        owner_user_id: UUID,
        name: str,
        agent_ids: list[UUID],
        allowed_agent_ids: set[UUID],
        agent_names: dict[UUID, str] | None = None,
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
        owner_user_id: UUID,
        with_preview: bool = True,
        agent_names: dict[UUID, str] | None = None,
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
        self, *, room_id: int, owner_user_id: UUID, agent_names: dict[UUID, str] | None = None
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
        owner_user_id: UUID,
        name: str,
        agent_names: dict[UUID, str] | None = None,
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


class SetRoomReplyMode:
    """切换房间回复模式（item 111 / S4a）：`mention`（只有 @ 唤醒）/ `digest`（免 @ 摘要）。

    `mention` 是默认且是升级前的行为；只有房主显式切到 `digest` 才会免 @ 唤醒。
    """

    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        room_id: int,
        owner_user_id: UUID,
        reply_mode: str,
        digest_window_seconds: int | None = None,
        agent_names: dict[UUID, str] | None = None,
    ) -> dict:
        mode = (reply_mode or "").strip()
        if mode not in REPLY_MODES:
            raise ReplyModeInvalid(
                f"reply_mode 只能是 {' / '.join(sorted(REPLY_MODES))}，收到 {reply_mode!r}"
            )
        if (
            digest_window_seconds is not None
            and digest_window_seconds not in DIGEST_WINDOW_CHOICES
        ):
            choices = " / ".join(str(item) for item in DIGEST_WINDOW_CHOICES)
            raise ReplyModeInvalid(
                f"digest_window_seconds 只能是 {choices}，收到 {digest_window_seconds!r}"
            )
        room = await _load_room(
            self.repo, room_id=room_id, owner_user_id=owner_user_id
        )
        previous = {
            "reply_mode": room.reply_mode,
            "digest_window_seconds": room.digest_window_seconds,
        }
        await self.repo.update_room(
            room_id=room_id,
            reply_mode=mode,
            digest_window_seconds=digest_window_seconds,
        )
        room = await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
        fact = _room_fact(room, agent_names)
        # 只加不改：旧字段原样，审计/前端需要「从哪档切到哪档」时读这个
        fact["previous"] = previous
        return fact


class DissolveRoom:
    """解散 = 软删（`archived_at`），历史消息保留可审计；成员摘要同步清理。"""

    def __init__(self, repo: RoomRepositoryPort, digests=None) -> None:
        self.repo = repo
        self.digests = digests

    async def execute(self, *, room_id: int, owner_user_id: UUID) -> dict:
        room = await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
        now = datetime.now(UTC)
        await self.repo.update_room(room_id=room_id, archived_at=now)
        if self.digests is not None:
            for agent_id in room.agent_ids:
                await self.digests.revoke_line(
                    agent_id=agent_id, line=f"room:{room_id}", now=now
                )
        return {"room_id": room_id, "archived": True}


class AddRoomMembers:
    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        room_id: int,
        owner_user_id: UUID,
        agent_ids: list[UUID],
        allowed_agent_ids: set[UUID],
        agent_names: dict[UUID, str] | None = None,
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
    """移除成员：只影响之后的唤醒，历史消息与引用不受影响。

    摘要例外：摘要来自房间原话，成员失去房间访问后必须同步失去这份派生材料。
    """

    def __init__(self, repo: RoomRepositoryPort, digests=None) -> None:
        self.repo = repo
        self.digests = digests

    async def execute(
        self,
        *,
        room_id: int,
        owner_user_id: UUID,
        agent_ids: list[UUID],
        agent_names: dict[UUID, str] | None = None,
    ) -> dict:
        room = await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
        drop = [a for a in dict.fromkeys(agent_ids or []) if a in room.agent_ids]
        if not drop:
            raise NotFound("成员不在房间里", code="room.agent_not_found")
        if len(room.agent_ids) - len(drop) < 1:
            raise InvalidArgument("房间至少要留一个 agent")
        await self.repo.remove_members(room_id=room_id, agent_ids=drop)
        if self.digests is not None:
            now = datetime.now(UTC)
            for agent_id in drop:
                await self.digests.revoke_line(
                    agent_id=agent_id, line=f"room:{room_id}", now=now
                )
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
        owner_user_id: UUID,
        after_id: int | None = None,
        before_id: int | None = None,
        limit: int = 50,
        agent_names: dict[UUID, str] | None = None,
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


class ListRoomMessagesForAgent:
    """agent 侧只读房间消息（交接卡用）：只返回自己所在、且归属同一 owner 的房间。

    不是用户 `/rooms/{id}/messages` 的数据面：不返回附件、不返回成员信息；房间不存在/
    不属于该 owner/本 agent 已不在房内一律 404，防止 agent 借 apikey 枚举或读别的房。
    """

    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        agent_id: UUID,
        owner_user_id: UUID | None,
        room_id: int,
        before_id: int | None = None,
        limit: int = 8,
    ) -> dict:
        if owner_user_id is None:
            raise NotFound("房间不存在", code="room.not_found")
        if limit < 1 or limit > 50:
            raise InvalidArgument("limit 必须在 1..50")
        room = await self.repo.get_room(room_id=room_id)
        if (
            room is None
            or room.owner_user_id != owner_user_id
            or agent_id not in room.agent_ids
        ):
            raise NotFound("房间不存在", code="room.not_found")
        messages = await self.repo.list_messages(
            room_id=room_id, before_id=before_id, limit=limit
        )
        return {
            "room_id": room.id,
            "room_name": room.name,
            "items": [
                {
                    "id": message.id,
                    "role": message.sender.value,
                    "content": message.content,
                    "created_at": (
                        to_beijing_iso(message.created_at)
                        if message.created_at
                        else None
                    ),
                    "recalled": message.recalled_at is not None,
                }
                for message in messages
                if message.sender.value in ("user", "agent")
            ],
        }


class MarkRoomRead:
    """已读：推进游标到给定 id（只前进不后退，重复调用幂等）。"""

    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(self, *, room_id: int, owner_user_id: UUID, last_read_id: int) -> dict:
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
        queue: ChatQueueRepositoryPort | None = None,
    ) -> None:
        self.repo = repo
        self.events = events
        self.store = store or AttachmentStore()
        # 生产路由注入持久队列：@ 命中的 P0 目标先入队，由 dispatcher 在空闲时逐条/逐目标
        # 投递；不传 queue 的旧调用方/单测保持直发事件的原行为。
        self.queue = queue

    async def execute(
        self,
        *,
        room_id: int,
        owner_user_id: UUID,
        user_id: UUID,
        content: str,
        client_message_id: str | None = None,
        agent_names: dict[UUID, str] | None = None,
        reply_to_id: int | None = None,
        attachments: list[dict] | None = None,
        now: datetime | None = None,
        target_agent_ids: list[UUID] | None = None,
        origin: str | None = None,
        event_meta: dict | None = None,
    ) -> dict:
        text = (content or "").strip()
        if not text:
            # 只发附件（图片 / 文件）是允许的，正文用占位符落库，方便列表摘要与上下文
            if not attachments:
                raise InvalidArgument("消息不能为空")
            text = "[附件]"
        ensure_plain_text(text, field="房间消息")
        room = await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
        if client_message_id is not None and not client_message_id.strip():
            raise InvalidArgument("client_message_id 不能为空字符串")
        # 外部通道（飞书入站）由调用方显式给 origin；不传就是控制台的 `human:room`
        event_origin = checked_origin(origin or "human:room")
        extra = dict(event_meta or {})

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
                    "targets": _resolve_targets(
                        existing.content, names, room.agent_ids, target_agent_ids
                    ),
                    "woken_agents": [],
                    "deduped": True,
                }
        if reply_to_id is not None:
            quoted = await self.repo.get_message(room_id=room_id, message_id=int(reply_to_id))
            if quoted is None:
                raise ReplyNotFound("引用的消息不存在")

        targets = _resolve_targets(text, names, room.agent_ids, target_agent_ids)
        message = await self.repo.append_message(
            room_id=room_id,
            sender=RoomSender.USER,
            sender_id=user_id,
            content=text,
            meta={"client_message_id": client_message_id, **extra},
            dedupe_key=dedupe_key,
            reply_to_id=int(reply_to_id) if reply_to_id is not None else None,
            mentions=targets,
        )
        if message.deduped:
            # 并发竞态去重命中：另一个请求刚提交了同一条消息，事件 / 摘要 / 附件等
            # 副作用已经在那边发生过（上面那次查重没看见是因为它还没提交）。
            # 与快路径同口径返回幂等回执，这里不再 touch_room / 发事件。
            existing = await self._with_attachments(message)
            return {
                "room": _room_fact(room, names),
                "message": _message_fact(existing, names),
                "targets": _resolve_targets(
                    existing.content, names, room.agent_ids, target_agent_ids
                ),
                "woken_agents": [],
                "deduped": True,
            }
        await self.repo.touch_room(
            room_id=room_id, message_id=message.id, preview=_preview(text)
        )
        # 引用的快照要立刻回填，否则回执里看不到引用块
        if reply_to_id is not None:
            message = (
                await self.repo.get_message(room_id=room_id, message_id=message.id)
            ) or message
        if attachments:
            # 先锁附件 key 再校验存在性：与孤儿清理互斥，直到调用方 commit（见 lock_upload_keys）
            await lock_upload_keys(self.repo, attachments)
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
        woken: list[UUID] = []
        queued_items: list[ChatQueueItem] = []
        if room.reply_mode == REPLY_MODE_DIGEST:
            # digest 模式：@all 不再逐人 P0（那是 8 条 full 会话），显式 @ 的单人仍 P0。
            # 外部通道若已把 @ 解析成具体 agent（`target_agent_ids`），正文里的 `@all`
            # 就只是文本，不再用来压制 P0——那不是它的职责。
            p0_targets: list[int] = (
                []
                if target_agent_ids is None and is_all_mention(text)
                else list(targets)
            )
        else:
            p0_targets = list(targets)
        for agent_id in p0_targets:
            payload = {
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
                **extra,
            }
            if self.queue is not None:
                item, _ = await self.queue.ensure_item(
                    ChatQueueItem(
                        id=None,
                        agent_id=agent_id,
                        scope=ChatQueueScope.ROOM.value,
                        room_id=room_id,
                        idempotency_key=room_idempotency_key(
                            room_id, agent_id, client_message_id, message.id
                        ),
                        client_message_id=client_message_id,
                        chat_message_id=None,
                        room_message_id=message.id,
                        content=text,
                        payload={
                            "room_id": room_id,
                            "room_name": room.name,
                            "members": payload["members"],
                            "room_context": payload["room_context"],
                        },
                        attachments=[
                            {
                                "name": att.name,
                                "kind": att.kind,
                                "size_bytes": att.size_bytes,
                                "mime": att.mime,
                            }
                            for att in message.attachments
                        ],
                        queue_mode=ChatQueueMode.ONE_BY_ONE.value,
                        status=ChatQueueStatus.QUEUED.value,
                        batch_id=payload["batch_id"],
                        origin=event_origin,
                        trace_id=None,
                        created_at=message.created_at,
                    )
                )
                queued_items.append(item)
                continue
            receipt = await self.events.execute(
                NewEvent(
                    type="human.directive",
                    subject_type="agent",
                    subject_id=str(agent_id),
                    payload=payload,
                    dedupe_key=f"room-directive:{message.id}:{agent_id}",
                    origin=event_origin,
                    trace_id=None,
                )
            )
            woken.extend(receipt.woken_agents)
        if room.reply_mode == REPLY_MODE_DIGEST:
            # 免 @：没被显式 @ 的成员走摘要（每 agent 每档窗口最多 1 条）
            digest_targets = [a for a in room.agent_ids if a not in set(p0_targets)]
            woken.extend(
                await self._publish_digest(
                    room=room,
                    names=names,
                    message_id=message.id,
                    recent=recent,
                    targets=digest_targets,
                    now=now,
                )
            )
        result = {
            "room": _room_fact(room, names),
            "message": _message_fact(message, names),
            "targets": targets,
            "woken_agents": sorted(set(woken)),
            "deduped": False,
        }
        if self.queue is not None:
            result["queue_items"] = [item.to_payload() for item in queued_items]
        return result

    async def _with_attachments(self, message: RoomMessage) -> RoomMessage:
        files = await self.repo.message_attachments(message_ids=[message.id])
        return replace(message, attachments=files.get(message.id, []))

    async def _publish_digest(
        self,
        *,
        room: ChatRoom,
        names: dict[UUID, str],
        message_id: int,
        recent: list[RoomMessage],
        targets: list[int],
        now: datetime | None = None,
    ) -> list[int]:
        """digest 模式：把这次发言合并成「每 agent 每档窗口最多 1 条」`room.digest`。

        档位来自房间配置 `room.digest_window_seconds`（10 分钟 / 1 小时），每条消息都
        重新读取房间，所以切换档位后下一条消息立即按新窗口桶化，不需要重启进程。

        为什么不能复用 `human.directive`：那是 P0，绕过静默 / 唤醒数 / token 三道预算，
        一条 `@all` 在 8 人房里就是 8 个 full 会话。`room.digest` 是 P2，撞闸照样被拦。

        合并的两层（缺一不可）：
        1. **滑窗查询**（严格口径）：`since = now - 档位窗口` 内已经投给这个 agent 的
           digest 就不再投 —— 「窗口内 N 条消息最多 1 次」由它保证；
        2. **桶化 `dedupe_key`**（并发兜底）：同一房间 × 同一 agent × 同一档位桶
           只有一个 key，`dedupe_key` 唯一约束让并发发布不会投出第二条。

        为什么不会 A↔B 循环：agent 的回复走 `AppendRoomAgentReply`，那条路径**零事件**，
        所以 B 的回复永远进不了这里；digest 只由「人」的发言产生，循环没有起点。

        投递成功后在消息流补一条 system 活动行（`meta.kind=room.digest`），记下这轮
        聚合了哪几条消息——UI 靠它画「已聚合 N 条」；它不计未读、不进 agent 上下文。
        """
        if not targets:
            return []
        now = now or datetime.now(UTC)
        window_seconds = room.digest_window_seconds or DIGEST_WINDOW_SECONDS
        window = digest_window(now, window_seconds)
        # 档位窗口：窗口内已经收到过摘要的 agent 不重复唤醒（1 条消息 1 次查询）
        already = await self.events.recent_targets(
            event_type=ROOM_DIGEST_TYPE,
            room_id=room.id,
            since=now - timedelta(seconds=window_seconds),
        )
        summary = _digest_summary(recent, names)
        summary_ids = [item.id for item in recent[-DIGEST_SUMMARY_MESSAGES:]]
        woken: list[UUID] = []
        delivered: list[int] = []
        for agent_id in targets[:MAX_DIGEST_TARGETS]:
            if agent_id in already:
                continue
            receipt = await self.events.execute(
                NewEvent(
                    type=ROOM_DIGEST_TYPE,
                    subject_type="room",
                    subject_id=str(room.id),
                    payload={
                        # 定向：`matching.targeted_away` 只投给这个 agent
                        "target_agent_id": agent_id,
                        # 房间级日 token 预算靠它生效（`wake.py` 的 `_room_id`）
                        "room_id": room.id,
                        "room_name": room.name,
                        "members": [names[a] for a in room.agent_ids],
                        "message_id": message_id,
                        "summary": summary,
                        "room_context": [
                            _context_line(item, names, self_id=agent_id) for item in recent
                        ],
                        # 回灌时原样带回 /agent/rooms/{id}/messages（回复或 room_noop 都可）
                        "batch_id": room_digest_batch_id(room.id, agent_id, window),
                        "window": window,
                        "window_seconds": window_seconds,
                        "reply_expectation": "reply_or_noop",
                    },
                    dedupe_key=f"room-digest:{room.id}:{agent_id}:{window}",
                    origin="human:room",
                    trace_id=None,
                )
            )
            delivered.append(agent_id)
            woken.extend(receipt.woken_agents)
        if delivered:
            # 活动行按触发消息幂等：重试同一 client_message_id 不会重复追加
            await self.repo.append_message(
                room_id=room.id,
                sender=RoomSender.SYSTEM,
                sender_id=None,
                content=f"已聚合 {len(summary_ids)} 条 · {len(delivered)} 个 agent",
                meta={
                    "kind": ROOM_DIGEST_ACTIVITY,
                    "agent_ids": delivered,
                    "message_ids": summary_ids,
                    "window": window,
                    "window_seconds": window_seconds,
                },
                dedupe_key=f"room-digest-note:{room.id}:{message_id}",
            )
        return woken


class RecallRoomMessage:
    """撤回（`docs/chat-ui.md` §4.4）：自己发的 / 自己名下 agent 发的消息，2 分钟内可撤。

    - 正文**保留**做审计，只打 `recalled_at / recalled_by / recalled_reason`；
    - 同一事务里先取消未派发的 room_queue 项（软取消），再标记消息撤回；
      加了锁的顺序与 EditChatQueueItem.execute() 一致，避免并发编辑撞死锁；
    - 已撤回的重复调用**幂等**（返回首次的 `recalled_at`，不覆盖首个操作者）；
    - 越权与不存在同一个答案（404 `room.message_not_found`），不拿 id 探别人房间。
    """

    def __init__(self, repo: RoomRepositoryPort, digests=None) -> None:
        self.repo = repo
        # 可选：摘要仓储。群消息撤回后重写所有成员在该房间线上的摘要。
        self.digests = digests

    async def execute(
        self,
        *,
        room_id: int,
        owner_user_id: UUID,
        actor: RecallActor,
        message_id: int,
        now: datetime | None = None,
    ) -> dict:
        await _load_room(self.repo, room_id=room_id, owner_user_id=owner_user_id)
        message = await self.repo.get_message(room_id=room_id, message_id=message_id)
        if message is None or not room_message_recallable(message, actor):
            raise NotFound("消息不存在", code="room.message_not_found")
        if message.recalled_at is not None:
            cancelled = await self.repo.cancel_undispatched_room_queue_items(
                room_id=room_id, message_id=message_id, at=now or datetime.now(UTC)
            )
            return {
                "message_id": message_id,
                "recalled_at": to_beijing_iso(message.recalled_at),
                "cancelled_queue_item_ids": cancelled,
            }
        moment = now or datetime.now(UTC)
        if message.created_at is not None:
            age = (moment - message.created_at).total_seconds()
            if age > RECALL_WINDOW_SECONDS:
                raise RecallExpired(f"超过 {RECALL_WINDOW_SECONDS} 秒的消息不能撤回")
        # 行锁写入顺序必须是「队列行 → 源消息行」：EditChatQueueItem.execute() 在
        # agent 咨询锁之后也是先写队列项、再写源消息，这一相对顺序保持一致。
        # 反过来（先写消息、后取消队列项）会与编辑路径在队列项/源消息两行上
        # 锁序相反，并发撤回+编辑撞 PG 死锁中止。
        # 注意：撤回路径不拿 agent 咨询锁，只约束这两类行的行锁顺序。
        cancelled = await self.repo.cancel_undispatched_room_queue_items(
            room_id=room_id, message_id=message_id, at=moment
        )
        await self.repo.recall_message(
            room_id=room_id, message_id=message_id, at=moment, recalled_by=actor.audit_label
        )
        # 撤回是纠错：各成员还没派发的房间队列项一并软取消，别让 agent 之后仍收到这条。
        # 已 claimed/sent 的项不动（撤回不能假装打断正在派发的一轮）。
        if self.digests is not None:
            await self.digests.redact_room_message(
                room_id=room_id, seq=message_id, now=moment
            )
        return {
            "message_id": message_id,
            "recalled_at": to_beijing_iso(moment),
            "cancelled_queue_item_ids": cancelled,
        }


class AppendRoomAgentReply:
    """agent 回灌：listener 跑完一轮后把回复写回房间（同一条流里，用户可见）。

    S1（`docs/design/agent-room-event-hub.md` §3.5）：写完消息再产事件——
    - 正文 **@ 了房内其他成员** → 逐人 `room.mention`（P0 定向），被 @ 的人立刻被唤醒；
    - 没 @ → 一条 `room.message`（P1），**只落库不唤醒**：房间每说一句都叫醒全体
      成员的广播成本不可控（设计 §6.1）。

    回复自动引用唤醒它的那条源消息（`reply_to_id`）：人 @ agent / agentA @ agentB
    在 `batch_id` 里都编码了源消息（见 `room_batch_source`），digest 唤醒没有单一
    源消息，不引用。源消息找不到就不引用，回帖本身照常落库。

    `events` / `directory` 缺省为 `None`：老调用点（测试、只回灌文本的场景）行为不变，
    不产事件。幂等命中（同一 batch 重投）不产事件——否则 listener 的重试会双投。
    """

    def __init__(
        self,
        repo: RoomRepositoryPort,
        events: PublishEvent | None = None,
        directory: AgentDirectoryPort | None = None,
    ) -> None:
        self.repo = repo
        self.events = events
        self.directory = directory

    async def execute(
        self,
        *,
        room_id: int,
        agent_id: UUID,
        content: str,
        batch_id: str | None = None,
        meta: dict | None = None,
        reply_to_id: int | None = None,
        now: datetime | None = None,
        # 提交由调用方负责：房间消息 + 整批 room.mention 必须同一事务，
        # 不能逐条 commit 留下「半批已投」的状态（对抗评审 P3）。
        commit: bool = False,
    ) -> dict:
        text = (content or "").strip()
        if not text:
            raise InvalidArgument("回复不能为空")
        ensure_plain_text(text)
        room = await self.repo.get_room(room_id=room_id)
        if room is None or room.archived_at is not None:
            raise NotFound("房间不存在", code="room.not_found")
        if agent_id not in room.agent_ids:
            raise NotFound("房间不存在", code="room.not_found")
        # batch_id 规范化（评审 F4）：strip + UUID 小写后的串同时用于归属校验和去重键，
        # 同一轮 batch 的合法变体（UUID 大小写 / 前后空白）不会自破幂等。
        if batch_id:
            batch_id = normalize_room_batch_id(batch_id) or None
        # batch_id 是平台按「房间 + 唤醒目标 agent」生成的，内嵌的 agent UUID 就是
        # 它唯一的主人（审计 P2-4）：拿别人的 batch 回灌既会占住对方的去重槽位，
        # 又能引用他人的源消息。归属不符必须拒绝，不能静默接受。
        parsed_batch = _split_room_batch_id(batch_id) if batch_id else None
        if parsed_batch is not None and parsed_batch[2] != agent_id:
            raise Forbidden(
                "batch_id 属于其他 agent，不能替他人回灌",
                code="room.batch_id_agent_mismatch",
                detail={"batch_id": batch_id},
            )
        # 去重键由服务端用规范化后的 `(agent_id, batch_id)` 生成：即使 batch 解析不出
        # 归属（非群聊格式），不同 agent 也永远落在不同槽位，跨 agent 不可抢注。
        dedupe_key = f"room-agent:{agent_id}:{batch_id}" if batch_id else None
        # 同一轮重复回灌（listener 重试）只留一条
        if dedupe_key:
            existing = await self.repo.find_message_by_dedupe(
                room_id=room_id, dedupe_key=dedupe_key
            )
            if existing is not None:
                return {"message": existing.to_payload(), "deduped": True}
        # 引用目标统一在用例内解析：listener 回灌、turn 物化两条入口口径一致
        if reply_to_id is None:
            reply_to_id = await self._resolve_reply_to(room_id=room_id, batch_id=batch_id)
        # 同一份 @ 目标同时用于落库（消息的 mentions）和投递：解析两次可能不一致，
        # 而且多查一次目录。不产事件的老路径保持 `mentions=None`（与改动前一致）。
        # 目录查询顺带把成员显示名带出来，供 `room.mention` 的 room 语境使用
        # （被 @ 的 agent 醒来后要知道房里都有谁、刚才是谁 @ 的它）。
        if self.events is not None:
            targets, names = await self._mention_targets(room, text, agent_id=agent_id)
        else:
            targets, names = None, {}
        message = await self.repo.append_message(
            room_id=room_id,
            sender=RoomSender.AGENT,
            sender_id=agent_id,
            content=text,
            batch_id=batch_id,
            # 超时中断标记（`partial` / `timed_out`）与单聊同源，写进消息 meta 供前端标注
            meta=meta,
            dedupe_key=dedupe_key,
            reply_to_id=reply_to_id,
            mentions=targets,
        )
        if message.deduped:
            # 竞态去重命中（同一 batch 被并发回灌）：真正插入的那次已经 touch 过房间、
            # 发过事件；这里只回幂等回执，不重复副作用。
            return {"message": message.to_payload(), "deduped": True}
        await self.repo.touch_room(
            room_id=room_id, message_id=message.id, preview=_preview(text)
        )
        if reply_to_id is not None:
            # 引用快照立刻回填，回执里就能看到引用块（与 `SendRoomMessage` 一致）
            message = (
                await self.repo.get_message(room_id=room_id, message_id=message.id)
            ) or message
        fact: dict = {"message": message.to_payload(), "deduped": False}
        if self.events is None:
            return fact
        fact.update(
            await self._publish(
                room=room, message=message, agent_id=agent_id, text=text,
                targets=targets or [], batch_id=batch_id, now=now or datetime.now(UTC),
                members=[names[item] for item in room.agent_ids if item in names],
                from_agent_name=names.get(agent_id, ""),
                commit=commit,
            )
        )
        return fact

    async def _resolve_reply_to(
        self, *, room_id: int, batch_id: str | None
    ) -> int | None:
        """把 batch 还原成唤醒它的那条源消息 id（找不到就 `None`，不抛错）。

        - agentA @ agentB：`mention{message_id}` 直接给 id（校验在房内）；
        - 人 @ agent：`client_message_id` 对应源消息的 dedupe_key 是
          `room-user:{client_message_id}`；
        - digest 唤醒没有单一源消息，不引用。
        """
        source = room_batch_source(batch_id) if batch_id else None
        if source is None:
            return None
        kind, value = source
        if kind == "mention":
            found = await self.repo.get_message(room_id=room_id, message_id=int(value))
        else:
            found = await self.repo.find_message_by_dedupe(
                room_id=room_id, dedupe_key=f"room-user:{value}"
            )
        return found.id if found is not None else None

    async def _mention_targets(
        self, room: ChatRoom, text: str, *, agent_id: UUID
    ) -> tuple[list[UUID], dict[UUID, str]]:
        """正文里 @ 到的房内**其他**成员（@ 自己不算，避免自己叫醒自己）+ 成员显示名。

        名字表和 targets 用同一次目录查询：分两次查会多一次 RPC，也可能拿到不一致的
        快照（`@` 解析一套名字、payload 里另一套名字）。
        """
        names = await member_names(self.directory, room)
        return (
            [
                target
                for target in parse_mentions(text, names)
                if target in room.agent_ids and target != agent_id
            ],
            names,
        )

    async def _publish(
        self,
        *,
        room: ChatRoom,
        message: RoomMessage,
        agent_id: UUID,
        text: str,
        targets: list[UUID],
        batch_id: str | None,
        now: datetime,
        members: Sequence[str] = (),
        from_agent_name: str = "",
        commit: bool = True,
    ) -> dict:
        if targets:
            delivered, skipped = await publish_room_mentions(
                self.events,  # type: ignore[arg-type]  # 调用方已判空
                room=room,
                message=message,
                from_agent_id=agent_id,
                targets=targets,
                content=text,
                now=now,
                members=members,
                from_agent_name=from_agent_name,
                commit=commit,
            )
            return {
                "mentions": [str(item) for item in targets],
                "mention_delivered": [str(item) for item in delivered],
                "mention_skipped": [str(item) for item in skipped],
            }
        # 没 @ 人：只落库。`wake_agents=False` 是硬闸——即使将来有人订了 room.message，
        # 也不会被这类事件叫醒（房间广播要等设计 §3.5 的 noop / 摘要通道）。
        await self.events.execute(  # type: ignore[union-attr]  # 调用方已判空
            NewEvent(
                type=ROOM_MESSAGE_TYPE,
                subject_type="room",
                subject_id=str(room.id),
                payload={
                    "room_id": room.id,
                    "room_name": room.name,
                    "message_id": message.id,
                    "from_agent_id": agent_id,
                    "content": text,
                    "batch_id": batch_id,
                },
                dedupe_key=f"room-message:{message.id}",
                origin=f"agent:{agent_id}",
            ),
            now=now,
            wake_agents=False,
            commit=commit,
        )
        return {"mentions": [], "mention_delivered": [], "mention_skipped": []}


class CreateRoomMention:
    """agent 主动 @ 房内其他成员（`event_create(room_id=…)` 的社交通道）。

    与人发言同一条链路：先落一条 `chat_room_message(agent)`（被 @ 的人醒来回复时才有
    可引用的消息、UI 里也看得到这句话），再逐人投 `room.mention`。

    不计 `agent.self_trigger` 的每日 3 条额度——那条额度是「防自激」的通用闸，@ 别人
    是社交行为，用「每 agent 每房间每小时」的社交配额（`room_mentions_per_hour`）。
    撞配额抛 429：这是 agent 显式发起的动作，应当立刻看到失败原因，而不是被静默丢弃。
    """

    def __init__(
        self,
        repo: RoomRepositoryPort,
        events: PublishEvent,
        directory: AgentDirectoryPort | None = None,
    ) -> None:
        self.repo = repo
        self.events = events
        self.directory = directory

    async def execute(
        self,
        *,
        room_id: int,
        agent_id: UUID,
        content: str,
        reason: str = "",
        now: datetime | None = None,
    ) -> dict:
        text = (content or "").strip()
        if not text:
            raise InvalidArgument("content 不能为空：@ 别人的那句话要带正文")
        ensure_plain_text(text)
        moment = now or datetime.now(UTC)
        room = await self.repo.get_room(room_id=room_id)
        if room is None or room.archived_at is not None or agent_id not in room.agent_ids:
            raise NotFound("房间不存在", code="room.not_found")
        names = await member_names(self.directory, room)
        targets = [
            target
            for target in parse_mentions(text, names)
            if target in room.agent_ids and target != agent_id
        ]
        if not targets:
            raise InvalidArgument(
                "@ 的名字要对上房内其他成员（看 room_context 里的 members）",
                code="room.mention_no_target",
            )
        limit = room_mention_limit()
        used = await room_mentions_used(
            self.events, room_id=room.id, agent_id=agent_id, now=moment
        )
        if limit > 0 and used >= limit:
            raise RateLimited(
                f"这个房间每小时最多 @ {limit} 次（社交配额）",
                code="room.mention_quota_exceeded",
                detail={"used": used, "limit": limit, "window_hours": ROOM_MENTION_WINDOW_HOURS},
            )
        message = await self.repo.append_message(
            room_id=room.id,
            sender=RoomSender.AGENT,
            sender_id=agent_id,
            content=text,
            meta={"kind": "room.mention", "reason": reason} if reason else {"kind": "room.mention"},
            mentions=targets,
        )
        await self.repo.touch_room(
            room_id=room.id, message_id=message.id, preview=_preview(text)
        )
        delivered, skipped = await publish_room_mentions(
            self.events,
            room=room,
            message=message,
            from_agent_id=agent_id,
            targets=targets,
            content=text,
            now=moment,
            members=[names[item] for item in room.agent_ids if item in names],
            from_agent_name=names.get(agent_id, ""),
            # 整批与房间消息同一事务，提交归路由（对抗评审 P3：不能半批残留）
            commit=False,
        )
        return {
            "room_id": room.id,
            "message": message.to_payload(),
            "targets": [str(item) for item in targets],
            "delivered": [str(item) for item in delivered],
            "skipped": [str(item) for item in skipped],
            "reason": reason,
            "used_in_window": used + len(delivered),
            "limit_per_hour": limit,
        }


class AppendRoomNoop:
    """agent 显式跳过（item 111 / S4a）：收到 `room.digest` 后决定不回。

    为什么要有它：免 @ 的房间里，沉默是最常见的正确反应。没有显式 skip，agent 只能靠
    「什么都不做」表达跳过，事后无法区分「看过但决定不说」和「没收到」。它不投任何事件
    ——所以 skip 本身不会再触发下一轮（否则跳过也会刷屏）。

    S4b：额外在消息流补一条 system 活动行（`meta.kind=room.noop`），刷新时 UI 显示
    「某某 已跳过」而不是把「没消息」误读成「没回应」。活动行按「房间 × agent × 档位桶」
    幂等，同一窗口内重复 skip 只留一条；不计未读、不覆盖会话摘要、不进 agent 上下文。
    """

    def __init__(self, repo: RoomRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        room_id: int,
        agent_id: UUID,
        reason: str = "",
        now: datetime | None = None,
    ) -> dict:
        room = await self.repo.get_room(room_id=room_id)
        if room is None or room.archived_at is not None:
            raise NotFound("房间不存在", code="room.not_found")
        if agent_id not in room.agent_ids:
            raise NotFound("房间不存在", code="room.not_found")
        reason = (reason or "").strip()[:200]
        window_seconds = room.digest_window_seconds or DIGEST_WINDOW_SECONDS
        window = digest_window(now or datetime.now(UTC), window_seconds)
        note = await self.repo.append_message(
            room_id=room_id,
            sender=RoomSender.SYSTEM,
            sender_id=agent_id,
            content="已跳过",
            meta={
                "kind": ROOM_NOOP_ACTIVITY,
                "agent_id": agent_id,
                "reason": reason,
                "window": window,
                "window_seconds": window_seconds,
            },
            dedupe_key=f"room-noop-note:{room_id}:{agent_id}:{window}",
        )
        return {
            "room_id": room_id,
            "agent_id": agent_id,
            "skipped": True,
            "reason": reason,
            "message_id": note.id,
        }
