"""turn 事件流用例：listener 写、前端/agent 读，服务端不再拼消息。

一次唤醒 = 一个 batch（`turn-{client_message_id}`）。listener 只把 CLI 输出映射成
`delta/progress/done/error/reset` 五类事件写库；`done` 由服务端物化成一条
`chat_message(agent)`，用 `(agent_id, batch_id)` 部分唯一索引保证只写一次。
"""
from __future__ import annotations

from app.agent.domain.models import (
    MAX_CHAT_CHARS,
    ChatRole,
    ConversationEventKind,
)
from app.agent.domain.ports import AgentRepositoryPort, ConversationRepositoryPort
from app.shared.kernel.errors import InvalidArgument

MAX_TURN_EVENTS = 200
#: 物化进 `meta.blocks` 的上限：卡片条数与思考全文长度（避免一条消息撑爆）
MAX_BLOCKS = 20
MAX_THINKING_CHARS = 8000


class AppendTurnEvents:
    """listener → 平台：追加一批事件（按 source_event_id 幂等），done 时物化 agent 气泡。"""

    def __init__(
        self, conversations: ConversationRepositoryPort, chat: AgentRepositoryPort
    ) -> None:
        self.conversations = conversations
        self.chat = chat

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
            text = text.strip()[:MAX_CHAT_CHARS]
            meta: dict = {"batch_id": batch_id, "streaming": False, "done": True}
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
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }

        return {
            "conversation_id": conversation.id,
            "batch_id": batch_id,
            "stored": [_event_payload(e) for e in stored],
            "count": len(stored),
            "message": message,
        }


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
    """listener 轮询：本轮是否被用户要求中断（每次开跑/流式中定时问）。"""

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(self, *, agent_id: int, batch_id: str) -> dict:
        conversation = await self.conversations.get_or_create_conversation(agent_id=agent_id)
        cancelled = await self.conversations.has_event_kind(
            conversation_id=conversation.id,
            batch_id=batch_id,
            kind=ConversationEventKind.CANCEL,
        )
        return {"batch_id": batch_id, "cancelled": cancelled}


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
    for event in events:
        if event.sequence <= reset_sequence or _kind(event) != ConversationEventKind.BLOCK.value:
            continue
        block = event.payload.get("block")
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "thinking":
            value = str(block.get("text") or "")
            if value:
                thinking = value[:MAX_THINKING_CHARS]
            continue
        if btype not in ("trade", "quote"):
            continue
        key = str(block.get("tool_use_id") or "")
        if not key:
            key = ":".join(
                str(block.get(field) or "")
                for field in ("type", "order_id", "code", "as_of")
            )
        if key in seen:
            continue
        seen.add(key)
        cards.append(block)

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
        "created_at": event.created_at.isoformat() if event.created_at else None,
    }