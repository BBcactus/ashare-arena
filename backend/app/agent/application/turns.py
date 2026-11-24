"""turn 事件流用例：listener 写、前端/agent 读，服务端不再拼消息。

一次唤醒 = 一个 batch（单聊 `turn-{client_message_id}`、群聊 `room{id}-{cmid}-{agent}`）。
listener 只把 CLI 输出映射成 `delta/progress/done/error/reset/...` 事件写库；
`done` 由**服务端按 batch_id 决定这条回复落哪**：
- 单聊 batch → 物化成一条 `chat_message(agent)`（`(agent_id, batch_id)` 唯一）；
- 群聊 batch → 物化成 `chat_room_message(agent)`，**不写单聊**（回复属于 @ 它的那个群）。

路由放在服务端而不是 listener：房间号在 batch_id 里是确定的，listener 的回灌只是
「额外尽力一次」（同 `dedupe_key` 幂等），旧版 listener 不回灌也不会把回复丢到单聊。
"""
from __future__ import annotations

import logging

from app.agent.application.content_guard import strip_invisible_chars
from app.agent.application.rooms import AppendRoomAgentReply, parse_room_batch_id
from app.agent.domain.models import (
    MAX_CHAT_CHARS,
    ChatRole,
    ConversationEventKind,
)
from app.agent.domain.ports import (
    AgentRepositoryPort,
    ConversationRepositoryPort,
    RoomRepositoryPort,
)
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.shared.kernel.time import to_beijing_iso

MAX_TURN_EVENTS = 200
#: 物化进 `meta.blocks` 的上限：卡片条数与思考全文长度（避免一条消息撑爆）
MAX_BLOCKS = 20
MAX_THINKING_CHARS = 8000

logger = logging.getLogger(__name__)


class AppendTurnEvents:
    """listener → 平台：追加一批事件（按 source_event_id 幂等），done 时物化 agent 气泡。"""

    def __init__(
        self,
        conversations: ConversationRepositoryPort,
        chat: AgentRepositoryPort,
        rooms: RoomRepositoryPort | None = None,
    ) -> None:
        self.conversations = conversations
        self.chat = chat
        # 群聊轮要写回房间；不传时退化为「一律当单聊」（旧调用方 / 单测）
        self.rooms = rooms

    async def execute(
        self,
        *,
        agent_id: int,
        batch_id: str,
        events: list[tuple[ConversationEventKind, dict, str]],
    ) -> dict:
        if not batch_id.strip():
            raise InvalidArgument("batch_id 不能为空")
        if not events:
            raise InvalidArgument("events 不能为空")
        if len(events) > MAX_TURN_EVENTS:
            raise InvalidArgument(f"单批事件不能超过 {MAX_TURN_EVENTS} 条")

        conversation = await self.conversations.get_or_create_conversation(agent_id=agent_id)
        stored = await self.conversations.append_events(
            conversation_id=conversation.id, batch_id=batch_id, events=events
        )

        message = None
        done_payload = next(
            (payload for kind, payload, _ in events if kind == ConversationEventKind.DONE),
            None,
        )
        if done_payload is not None:
            text = str(done_payload.get("text") or done_payload.get("content") or "")
            if not text:
                # done 没带全文：按 sequence 拼接已落库的 delta
                text = await self.conversations.batch_text(
                    conversation_id=conversation.id, batch_id=batch_id
                )
            text, removed = strip_invisible_chars(text.strip())
            if removed:
                # 这条链路没有 HTTP 调用方（listener 批量重投），400 只会让整批事件反复重试，
                # 所以降级为清洗 + 告警；主动发消息的入口仍然是 400（见 content_guard）。
                logger.warning(
                    "turn 物化正文含不可见字符，已清洗 removed=%d agent=%s batch=%s",
                    removed,
                    agent_id,
                    batch_id,
                )
            text = text[:MAX_CHAT_CHARS]
            room_message, room_id = await self._append_room_reply(
                agent_id=agent_id, batch_id=batch_id, text=text
            )
            if room_message is not None:
                # 群聊轮：回复只落房间，绝不写进单聊（否则用户在单聊里会看到群里的回答）
                message = {
                    "id": room_message["id"],
                    "batch_id": batch_id,
                    "room_id": room_id,
                    "content": room_message["content"],
                    "blocks": [],
                    "created_at": room_message.get("created_at"),
                }
            else:
                meta: dict = {"batch_id": batch_id, "streaming": False, "done": True}
                # 离线队列合并：这一轮回答的是哪几条用户消息带来的几个 batch
                # （回复只物化在最新 batch 上，原始 batch 记在 meta 里可追溯）
                merged_batch_ids = done_payload.get("merged_batch_ids")
                if isinstance(merged_batch_ids, list) and merged_batch_ids:
                    meta["merged_batch_ids"] = [str(item) for item in merged_batch_ids]
                blocks = _collect_blocks(
                    await self.conversations.list_events(
                        conversation_id=conversation.id, batch_id=batch_id, limit=5000
                    )
                )
                if blocks:
                    meta["blocks"] = blocks
                row, _created = await self.chat.ensure_chat_message(
                    agent_id=agent_id,
                    role=ChatRole.AGENT,
                    content=text,
                    batch_id=batch_id,
                    meta=meta,
                )
                message = {
                    "id": row.id,
                    "batch_id": batch_id,
                    "content": row.content,
                    "blocks": blocks,
                    "created_at": to_beijing_iso(row.created_at) if row.created_at else None,
                }

        return {
            "conversation_id": conversation.id,
            "batch_id": batch_id,
            "stored": [_event_payload(e) for e in stored],
            "count": len(stored),
            "message": message,
        }

    async def _append_room_reply(
        self, *, agent_id: int, batch_id: str, text: str
    ) -> tuple[dict | None, int | None]:
        """群聊轮：把回复写回 batch 指定的房间；不是群聊轮或房间已不可写则返回 `(None, None)`。

        房间被解散 / agent 被移出成员时退回单聊物化——回复不能凭空丢掉。
        """
        parsed = parse_room_batch_id(batch_id)
        if not text or parsed is None or self.rooms is None:
            return None, None
        room_id, _agent = parsed
        room = await self.rooms.get_room(room_id=room_id)
        if room is None or room.archived_at is not None or agent_id not in room.agent_ids:
            return None, None
        fact = await AppendRoomAgentReply(self.rooms).execute(
            room_id=room_id,
            agent_id=agent_id,
            content=text,
            batch_id=batch_id,
        )
        return fact["message"], room_id


class ListTurnEvents:
    """按 sequence 回放一个 batch 的事件（SSE 与轮询共用）。"""

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(
        self,
        *,
        agent_id: int,
        batch_id: str,
        after_sequence: int | None = None,
        limit: int = 500,
    ) -> dict:
        conversation = await self.conversations.get_or_create_conversation(agent_id=agent_id)
        events = await self.conversations.list_events(
            conversation_id=conversation.id,
            batch_id=batch_id,
            after_sequence=after_sequence,
            limit=limit,
        )
        return {
            "conversation_id": conversation.id,
            "batch_id": batch_id,
            "items": [_event_payload(e) for e in events],
            "count": len(events),
            # 终态看整个 batch，不看本次切片：断线重连读到空切片也要能收尾
            "finished": await self.conversations.has_terminal_event(
                conversation_id=conversation.id, batch_id=batch_id
            ),
        }


class RequestTurnCancel:
    """用户点「中断」：往该 batch 写一条 `cancel` 事件（幂等），listener 轮询到就杀 CLI。

    写事件而不是直接杀进程，是因为平台不知道 CLI 在本机哪个进程里；
    事件流是唯一双向通道（`docs/agent-lifecycle.md` §S2）。
    """

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(self, *, agent_id: int, batch_id: str) -> dict:
        if not batch_id.strip():
            raise InvalidArgument("batch_id 不能为空")
        await _ensure_batch_belongs_to_agent(
            self.conversations, agent_id=agent_id, batch_id=batch_id
        )
        conversation = await self.conversations.get_or_create_conversation(agent_id=agent_id)
        if await self.conversations.has_terminal_event(
            conversation_id=conversation.id, batch_id=batch_id
        ):
            # 已经结束的轮次没有可中断的东西——幂等返回，前端刷新状态即可
            return {"batch_id": batch_id, "cancelled": False, "reason": "finished"}
        stored = await self.conversations.append_events(
            conversation_id=conversation.id,
            batch_id=batch_id,
            events=[(ConversationEventKind.CANCEL, {"message": "用户请求中断"}, f"{batch_id}:cancel")],
        )
        return {
            "batch_id": batch_id,
            "cancelled": bool(stored),
            # 重复点：事件已存在（source_event_id 幂等），listener 仍会看到
            "reason": "already_requested" if not stored else "requested",
        }


class GetTurnCancel:
    """listener 轮询：本轮是否被用户要求中断（每次开跑/流式中定时问）。

    `cancel` 是**对某一次执行**的指令，不是对 batch 的永久标记：只要该 batch 已经写出
    终态事件（done/error），上一次执行就已经收尾，重投进来的新一轮不该再被同一条
    cancel 杀掉。老实现只看「有没有 cancel 事件」，于是超时重投进来的每一轮都在 1.4
    秒内被杀并再写一条「已中断（用户取消）」（item 168：同一条消息被回放 4 次）。
    现在多返回 `finished`，listener 用它做「重投幂等跳过」的前置判断。
    """

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(self, *, agent_id: int, batch_id: str) -> dict:
        await _ensure_batch_belongs_to_agent(
            self.conversations, agent_id=agent_id, batch_id=batch_id
        )
        conversation = await self.conversations.get_or_create_conversation(agent_id=agent_id)
        finished = await self.conversations.has_terminal_event(
            conversation_id=conversation.id, batch_id=batch_id
        )
        cancelled = False
        if not finished:
            cancelled = await self.conversations.has_event_kind(
                conversation_id=conversation.id,
                batch_id=batch_id,
                kind=ConversationEventKind.CANCEL,
            )
        return {"batch_id": batch_id, "cancelled": cancelled, "finished": finished}


async def _ensure_batch_belongs_to_agent(
    conversations: ConversationRepositoryPort, *, agent_id: int, batch_id: str
) -> None:
    """batch 必须属于该 agent，否则 409 且不写事件。

    前端切换会话时曾把上一个 agent 的 batch 带过来，以当前 agent 身份取消：
    事件写进了当前 agent 的会话，把另一个 agent 的回合标成 cancel
    （2026-11-24 的 `agent_conversation_events` id 946）。归属不明（库里一条
    事件都没有）同样拒绝——宁可让前端刷新后重试，也不猜着写。
    """
    if not await conversations.batch_belongs_to_agent(agent_id=agent_id, batch_id=batch_id):
        raise Conflict(
            "batch 不属于该 agent",
            code="turn.batch_mismatch",
            detail={"batch_id": batch_id, "agent_id": agent_id},
        )


class GetCliSession:
    """读该 agent 在某个 CLI 上的会话号（listener 每轮开跑前问一次）。"""

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(self, *, agent_id: int, cli: str) -> dict:
        return {
            "cli": cli,
            "session_id": await self.conversations.get_cli_session(agent_id=agent_id, cli=cli),
        }


class SetCliSession:
    """记录/清除 CLI 会话号（续用失败时传空串降级回全量 prompt）。"""

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(self, *, agent_id: int, cli: str, session_id: str) -> dict:
        await self.conversations.set_cli_session(
            agent_id=agent_id, cli=cli, session_id=session_id
        )
        return {"cli": cli, "session_id": session_id}


def _collect_blocks(events) -> list[dict]:
    """把一个 batch 的 block 事件汇总成 `meta.blocks`。

    - 只认最后一次 `reset` 之后的事件：续用会话失败重跑时，前半截卡片不算数；
    - `thinking` 只保留最后一份快照（listener 发的是累计全文）；
    - `trade` / `quote` 按 `tool_use_id` 去重（缺 id 时退化为业务键）。
    """
    reset_sequence = -1
    for event in events:
        if _kind(event) == ConversationEventKind.RESET.value:
            reset_sequence = event.sequence

    thinking = ""
    cards: list[dict] = []
    seen: set[str] = set()

    def add_card(block: dict) -> None:
        btype = block.get("type")
        if btype not in ("trade", "quote"):
            return
        key = str(block.get("tool_use_id") or "")
        if not key:
            key = ":".join(
                str(block.get(field) or "")
                for field in ("type", "order_id", "code", "as_of")
            )
        if key in seen:
            return
        seen.add(key)
        cards.append(block)

    for event in events:
        if event.sequence <= reset_sequence:
            continue
        kind = _kind(event)
        # ACP 传输把卡片挂在 tool_result.blocks 上（CLI 传输走 block 事件），两条都收
        if kind == ConversationEventKind.TOOL_RESULT.value:
            for item in event.payload.get("blocks") or []:
                if isinstance(item, dict):
                    add_card(item)
            continue
        if kind != ConversationEventKind.BLOCK.value:
            continue
        block = event.payload.get("block")
        if not isinstance(block, dict):
            continue
        if block.get("type") == "thinking":
            value = str(block.get("text") or "")
            if value:
                thinking = value[:MAX_THINKING_CHARS]
            continue
        add_card(block)

    out: list[dict] = []
    if thinking:
        out.append({"type": "thinking", "text": thinking})
    out.extend(cards[:MAX_BLOCKS])
    return out


def _kind(event) -> str:
    kind = event.kind
    return getattr(kind, "value", str(kind))


def _event_payload(event) -> dict:
    return {
        "sequence": event.sequence,
        "kind": event.kind.value,
        "payload": event.payload,
        "source_event_id": event.source_event_id,
        "created_at": to_beijing_iso(event.created_at) if event.created_at else None,
    }