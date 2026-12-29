"""turn 事件流单测（不连库）。

覆盖：`POST /agent/messages` 的 client_message_id 幂等、事件按 source_event_id 去重、
done 只物化一条 agent 气泡、done 缺全文时按 delta 拼接、按 sequence 回放与终态判定。
连库语义（部分唯一索引、原子序号）由迁移冒烟 + 真机联调覆盖。
"""
from __future__ import annotations

from datetime import datetime

import pytest

from app.agent.application.chat import SendDirective, batch_id_for
from app.agent.application.turns import (
    AppendTurnEvents,
    GetTurnCancel,
    ListTurnEvents,
    RequestTurnCancel,
)
from app.agent.domain.models import (
    AgentConversation,
    ChatMessage,
    ChatRole,
    ConversationEvent,
    ConversationEventKind,
)
from app.shared.kernel.errors import Conflict
from app.shared.kernel.time import CN_TZ

NOW = datetime(2026, 11, 21, 10, 0, 0, tzinfo=CN_TZ)


class FakeChatRepo:
    def __init__(self) -> None:
        self.chat: list[ChatMessage] = []
        self._next = 1

    async def ensure_chat_message(
        self,
        *,
        agent_id: int,
        role: ChatRole | str,
        content: str,
        batch_id: str | None = None,
        client_message_id: str | None = None,
        trace_id: str | None = None,
        meta: dict | None = None,
    ) -> tuple[ChatMessage, bool]:
        for message in self.chat:
            if message.agent_id != agent_id:
                continue
            if client_message_id is not None and message.client_message_id == client_message_id:
                return message, False
            if (
                client_message_id is None
                and batch_id is not None
                and message.batch_id == batch_id
                and message.role == ChatRole(str(role))
            ):
                return message, False
        message = ChatMessage(
            id=self._next,
            agent_id=agent_id,
            role=ChatRole(str(role)),
            content=content,
            trace_id=trace_id,
            batch_id=batch_id,
            client_message_id=client_message_id,
            meta=meta or {},
            created_at=NOW,
        )
        self._next += 1
        self.chat.append(message)
        return message, True

    async def chat_attachments(self, *, message_ids: list[int]) -> dict:
        return {}

    async def add_chat_attachments(self, *, message_id: int, items: list[dict]) -> list:
        return []


class FakeConversationRepo:
    def __init__(self) -> None:
        self.conversations: dict[int, AgentConversation] = {}
        self.events: list[ConversationEvent] = []
        self.cli_sessions: dict[tuple[int, str], str] = {}
        self._next_conv = 1
        self._next_event = 1

    async def get_or_create_conversation(
        self, *, agent_id: int, title: str = ""
    ) -> AgentConversation:
        for conversation in self.conversations.values():
            if conversation.agent_id == agent_id:
                return conversation
        conversation = AgentConversation(
            id=self._next_conv, agent_id=agent_id, title=title, last_sequence=0
        )
        self._next_conv += 1
        self.conversations[conversation.id] = conversation
        return conversation

    async def append_events(
        self,
        *,
        conversation_id: int,
        batch_id: str,
        events: list[tuple[ConversationEventKind | str, dict, str]],
    ) -> list[ConversationEvent]:
        conversation = self.conversations[conversation_id]
        seen = {event.source_event_id for event in self.events}
        stored: list[ConversationEvent] = []
        for kind, payload, source_event_id in events:
            conversation = AgentConversation(
                id=conversation.id,
                agent_id=conversation.agent_id,
                title=conversation.title,
                last_sequence=conversation.last_sequence + 1,
            )
            self.conversations[conversation_id] = conversation
            if source_event_id in seen:
                continue  # 序号留洞，与真实 ON CONFLICT DO NOTHING 一致
            seen.add(source_event_id)
            event = ConversationEvent(
                id=self._next_event,
                conversation_id=conversation_id,
                batch_id=batch_id,
                sequence=conversation.last_sequence,
                kind=ConversationEventKind(str(kind)),
                payload=dict(payload),
                source_event_id=source_event_id,
                created_at=NOW,
            )
            self._next_event += 1
            self.events.append(event)
            stored.append(event)
        return stored

    async def list_events(
        self,
        *,
        conversation_id: int,
        batch_id: str,
        after_sequence: int | None = None,
        limit: int = 500,
    ) -> list[ConversationEvent]:
        rows = [
            e
            for e in self.events
            if e.conversation_id == conversation_id and e.batch_id == batch_id
        ]
        if after_sequence is not None:
            rows = [e for e in rows if e.sequence > after_sequence]
        return rows[:limit]

    async def batch_text(self, *, conversation_id: int, batch_id: str) -> str:
        buf = ""
        for event in await self.list_events(
            conversation_id=conversation_id, batch_id=batch_id, limit=10000
        ):
            if event.kind in (ConversationEventKind.DELTA, ConversationEventKind.TEXT):
                buf += str(event.payload.get("text") or "")
            elif event.kind == ConversationEventKind.RESET:
                buf = str(event.payload.get("text") or "")
        return buf

    async def get_cli_session(self, *, agent_id: int, cli: str) -> str:
        key = (agent_id, cli)
        return self.cli_sessions.get(key, "")

    async def set_cli_session(self, *, agent_id: int, cli: str, session_id: str) -> None:
        key = (agent_id, cli)
        if session_id:
            self.cli_sessions[key] = session_id
        else:
            self.cli_sessions.pop(key, None)

    async def has_event_kind(
        self, *, conversation_id: int, batch_id: str, kind: ConversationEventKind | str
    ) -> bool:
        return any(
            e.conversation_id == conversation_id
            and e.batch_id == batch_id
            and e.kind == ConversationEventKind(str(kind))
            for e in self.events
        )

    async def has_terminal_event(self, *, conversation_id: int, batch_id: str) -> bool:
        return any(
            e.conversation_id == conversation_id
            and e.batch_id == batch_id
            and e.kind in (ConversationEventKind.DONE, ConversationEventKind.ERROR)
            for e in self.events
        )

    async def batch_scope(self, *, agent_id: int, batch_id: str) -> str:
        owners = {
            self.conversations[event.conversation_id].agent_id
            for event in self.events
            if event.batch_id == batch_id
        }
        if agent_id in owners:
            return "owned"
        return "foreign" if owners else "expired"


async def claim_batch(repo: FakeConversationRepo, agent_id: int, batch_id: str) -> None:
    """模拟真实链路：batch 由发给该 agent 的消息产生，发消息即写一条 `ack` 回执。"""
    conversation = await repo.get_or_create_conversation(agent_id=agent_id)
    await repo.append_events(
        conversation_id=conversation.id,
        batch_id=batch_id,
        events=[
            (ConversationEventKind.PROGRESS, {"message": "已投递"}, f"{batch_id}:ack")
        ],
    )


class FakeEventPublisher:
    def __init__(self) -> None:
        self.published = []

    async def execute(self, event):
        self.published.append(event)
        return type(
            "Receipt",
            (),
            {"event": type("E", (), {"id": len(self.published)})(), "woken_agents": [1]},
        )()


async def test_send_directive_is_idempotent_by_client_message_id() -> None:
    repo = FakeChatRepo()
    events = FakeEventPublisher()
    use_case = SendDirective(repo, events)  # type: ignore[arg-type]

    first = await use_case.execute(
        agent_id=1, content="在吗", client_message_id="c-1"
    )
    second = await use_case.execute(
        agent_id=1, content="在吗", client_message_id="c-1"
    )

    assert first["deduped"] is False
    assert second["deduped"] is True
    assert second["event_id"] is None
    assert len(repo.chat) == 1
    assert len(events.published) == 1
    assert first["batch_id"] == batch_id_for("c-1")
    assert events.published[0].payload["batch_id"] == "turn-c-1"


async def test_done_materializes_agent_message_once() -> None:
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    use_case = AppendTurnEvents(conversations, chat)  # type: ignore[arg-type]
    batch = "turn-c-1"

    first = await use_case.execute(
        agent_id=1,
        batch_id=batch,
        events=[
            (ConversationEventKind.DELTA, {"text": "在线"}, "e-1"),
            (ConversationEventKind.DONE, {"text": "在线探测"}, "e-2"),
        ],
    )
    replay = await use_case.execute(
        agent_id=1,
        batch_id=batch,
        events=[
            (ConversationEventKind.DELTA, {"text": "在线"}, "e-1"),
            (ConversationEventKind.DONE, {"text": "在线探测"}, "e-2"),
        ],
    )

    assert first["count"] == 2
    assert replay["count"] == 0  # source_event_id 重复，全部丢弃
    assert len(chat.chat) == 1
    assert chat.chat[0].role == ChatRole.AGENT
    assert chat.chat[0].content == "在线探测"
    assert chat.chat[0].batch_id == batch
    assert replay["message"]["id"] == first["message"]["id"]


async def test_error_materializes_durable_failure_without_fake_reply() -> None:
    """provider 失败不能只留一条 error 事件：刷新后历史里要有失败记录（item 541）。"""
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    publisher = FakeEventPublisher()
    use_case = AppendTurnEvents(conversations, chat, events=publisher)  # type: ignore[arg-type]
    batch = "turn-fail-1"
    events = [
        (ConversationEventKind.DELTA, {"text": "先看到半截回答"}, "e-1"),
        (
            ConversationEventKind.ERROR,
            {
                "message": "Insufficient Balance (api_key=sk-secret-123)",
                "code": "quota",
                "retryable": False,
                "prompt_submitted": True,
                "uncertain": True,
            },
            "e-2",
        ),
    ]

    first = await use_case.execute(agent_id=1, batch_id=batch, events=events)
    replay = await use_case.execute(agent_id=1, batch_id=batch, events=events)

    assert len(chat.chat) == 1
    message = chat.chat[0]
    assert message.role == ChatRole.AGENT
    assert message.batch_id == batch
    assert message.content.startswith("本轮执行失败：")
    assert "Insufficient Balance" in message.content
    assert "sk-secret-123" not in message.content
    failure = message.meta["failure"]
    assert failure["code"] == "quota"
    assert failure["prompt_submitted"] is True
    assert failure["uncertain"] is True
    assert failure["retryable"] is False
    assert "sk-secret-123" not in failure["reason"]
    assert failure["partial_text"] == "先看到半截回答"
    assert message.meta["done"] is True and message.meta["streaming"] is False
    # 失败不是成功回复：不产 `agent.reply`
    assert publisher.published == []
    assert first["message"]["id"] == replay["message"]["id"]
    assert replay["count"] == 0
    assert replay["message"]["failure"]["code"] == "quota"


async def test_error_with_empty_message_still_has_readable_failure() -> None:
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    use_case = AppendTurnEvents(conversations, chat)  # type: ignore[arg-type]
    batch = "turn-fail-empty"
    await use_case.execute(
        agent_id=1,
        batch_id=batch,
        events=[
            (
                ConversationEventKind.ERROR,
                {"message": "   ", "cancelled": True, "prompt_submitted": False},
                "e-1",
            ),
        ],
    )

    assert len(chat.chat) == 1
    failure = chat.chat[0].meta["failure"]
    assert failure["code"] == "error"
    assert failure["reason"] == "listener 未返回失败原因"
    assert failure["prompt_submitted"] is False
    assert failure["uncertain"] is False
    assert failure["cancelled"] is True
    assert chat.chat[0].content == "本轮执行失败：listener 未返回失败原因"


async def test_done_with_empty_text_does_not_materialize_message() -> None:
    """空正文的 done（noop 轮）不物化消息：/chat 里不该出现空气泡。"""
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    use_case = AppendTurnEvents(conversations, chat)  # type: ignore[arg-type]
    batch = "turn-empty-1"

    result = await use_case.execute(
        agent_id=1,
        batch_id=batch,
        events=[
            (ConversationEventKind.DONE, {"text": ""}, "e-1"),
        ],
    )

    assert result["message"] is None
    assert chat.chat == []
    assert result["count"] == 1  # 事件本身照常落库


async def test_done_with_partial_flag_marks_message_meta() -> None:
    """超时中断的 done：正文照常物化（不能丢），meta 带 `partial`/`timed_out` 让前端

    刷新后仍能标出「已完成的部分 + 被中断」（owner 2026-11-30）。
    """
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    use_case = AppendTurnEvents(conversations, chat)  # type: ignore[arg-type]
    batch = "turn-partial-1"

    await use_case.execute(
        agent_id=1,
        batch_id=batch,
        events=[
            (
                ConversationEventKind.DONE,
                {"text": "已产出的部分", "partial": True, "timed_out": True},
                "e-1",
            ),
        ],
    )

    assert len(chat.chat) == 1
    assert chat.chat[0].content == "已产出的部分"
    assert chat.chat[0].meta["partial"] is True
    assert chat.chat[0].meta["timed_out"] is True
    assert chat.chat[0].meta["done"] is True


async def test_done_with_stopped_flag_marks_process_stop() -> None:
    """listener 被要求停止（SIGTERM / Ctrl+C）时落的 partial：`meta.stopped` 记原因。"""
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    use_case = AppendTurnEvents(conversations, chat)  # type: ignore[arg-type]

    await use_case.execute(
        agent_id=1,
        batch_id="turn-stopped-1",
        events=[
            (
                ConversationEventKind.DONE,
                {"text": "半截复盘", "partial": True, "stopped": True},
                "e-1",
            ),
        ],
    )

    assert chat.chat[0].content == "半截复盘"
    assert chat.chat[0].meta["partial"] is True
    assert chat.chat[0].meta["stopped"] is True
    assert "timed_out" not in chat.chat[0].meta  # 停止不是超时


async def test_done_without_partial_flag_has_no_partial_marker() -> None:
    """正常收尾不写 partial 标记：别让每条回复都被当成「部分完成」。"""
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    use_case = AppendTurnEvents(conversations, chat)  # type: ignore[arg-type]

    await use_case.execute(
        agent_id=1,
        batch_id="turn-full-1",
        events=[(ConversationEventKind.DONE, {"text": "完整回答"}, "e-1")],
    )

    assert "partial" not in chat.chat[0].meta
    assert "timed_out" not in chat.chat[0].meta


async def test_done_materializes_blocks_into_message_meta() -> None:
    """S4：block 事件汇总成 `meta.blocks`——思考取最后一份快照，卡片去重保序。"""
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    use_case = AppendTurnEvents(conversations, chat)  # type: ignore[arg-type]
    batch = "turn-b-1"

    fact = await use_case.execute(
        agent_id=1,
        batch_id=batch,
        events=[
            (ConversationEventKind.BLOCK, {"block": {"type": "thinking", "text": "看"}}, "b1"),
            (ConversationEventKind.BLOCK, {"block": {"type": "thinking", "text": "看盘口"}}, "b2"),
            (
                ConversationEventKind.BLOCK,
                {"block": {"type": "quote", "tool_use_id": "u1", "code": "600000"}},
                "b3",
            ),
            (
                ConversationEventKind.BLOCK,
                {"block": {"type": "trade", "tool_use_id": "u2", "order_id": 9}},
                "b4",
            ),
            # 同一 tool_use 的重复块（重放）只留一份
            (
                ConversationEventKind.BLOCK,
                {"block": {"type": "trade", "tool_use_id": "u2", "order_id": 9}},
                "b5",
            ),
            (ConversationEventKind.DELTA, {"text": "已下单"}, "b6"),
            (ConversationEventKind.DONE, {"text": "已下单"}, "b7"),
        ],
    )

    blocks = fact["message"]["blocks"]
    assert [block["type"] for block in blocks] == ["thinking", "quote", "trade"]
    assert blocks[0]["text"] == "看盘口"
    assert chat.chat[0].meta["blocks"] == blocks


async def test_done_collects_cards_from_tool_result_blocks() -> None:
    """ACP 传输：卡片挂在 `tool_result.blocks` 上，也要进 `meta.blocks`（并与 block 事件去重）。"""
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    use_case = AppendTurnEvents(conversations, chat)  # type: ignore[arg-type]

    fact = await use_case.execute(
        agent_id=1,
        batch_id="turn-b-3",
        events=[
            (
                ConversationEventKind.TOOL_RESULT,
                {"call_id": "c1", "status": "ok", "blocks": [
                    {"type": "quote", "tool_use_id": "c1", "code": "600000"},
                ]},
                "t1",
            ),
            (
                ConversationEventKind.TOOL_RESULT,
                {"call_id": "c2", "status": "ok", "blocks": [
                    {"type": "trade", "tool_use_id": "c2", "order_id": 11},
                ]},
                "t2",
            ),
            # 同一个卡片再来一次（重放）：去重
            (
                ConversationEventKind.TOOL_RESULT,
                {"call_id": "c2", "status": "ok", "blocks": [
                    {"type": "trade", "tool_use_id": "c2", "order_id": 11},
                ]},
                "t3",
            ),
            (ConversationEventKind.TEXT, {"text": "查完了"}, "t4"),
            (ConversationEventKind.DONE, {"text": "查完了"}, "t5"),
        ],
    )

    assert [block["type"] for block in fact["message"]["blocks"]] == ["quote", "trade"]


async def test_batch_text_concatenates_text_kind() -> None:
    """done 没带全文时按已落库的 `text` 事件拼接（ACP 传输不写 delta）。"""
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    use_case = AppendTurnEvents(conversations, chat)  # type: ignore[arg-type]

    fact = await use_case.execute(
        agent_id=1,
        batch_id="turn-c-3",
        events=[
            (ConversationEventKind.TEXT, {"text": "你好"}, "x1"),
            (ConversationEventKind.RESET, {"reason": "retry", "text": ""}, "x2"),
            (ConversationEventKind.TEXT, {"text": "重启后"}, "x3"),
            (ConversationEventKind.DONE, {}, "x4"),
        ],
    )

    assert fact["message"]["content"] == "重启后"


async def test_blocks_before_last_reset_are_dropped() -> None:
    """续用会话失败重跑：reset 之前的思考与卡片不算数。"""
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    use_case = AppendTurnEvents(conversations, chat)  # type: ignore[arg-type]

    fact = await use_case.execute(
        agent_id=1,
        batch_id="turn-b-2",
        events=[
            (ConversationEventKind.BLOCK, {"block": {"type": "thinking", "text": "旧的"}}, "r1"),
            (ConversationEventKind.RESET, {"reason": "retry"}, "r2"),
            (ConversationEventKind.BLOCK, {"block": {"type": "thinking", "text": "新的"}}, "r3"),
            (ConversationEventKind.DONE, {"text": "好了"}, "r4"),
        ],
    )

    assert [block["text"] for block in fact["message"]["blocks"]] == ["新的"]


async def test_done_without_text_uses_concatenated_deltas() -> None:
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    use_case = AppendTurnEvents(conversations, chat)  # type: ignore[arg-type]

    fact = await use_case.execute(
        agent_id=1,
        batch_id="turn-c-2",
        events=[
            (ConversationEventKind.DELTA, {"text": "你好"}, "a"),
            (ConversationEventKind.PROGRESS, {"text": "调工具中"}, "b"),
            (ConversationEventKind.DELTA, {"text": "，我在"}, "c"),
            (ConversationEventKind.DONE, {}, "d"),
        ],
    )

    assert fact["message"]["content"] == "你好，我在"
    assert chat.chat[0].content == "你好，我在"


async def test_reset_replaces_streamed_text() -> None:
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    use_case = AppendTurnEvents(conversations, chat)  # type: ignore[arg-type]

    fact = await use_case.execute(
        agent_id=1,
        batch_id="turn-c-3",
        events=[
            (ConversationEventKind.DELTA, {"text": "半截"}, "a"),
            (ConversationEventKind.RESET, {"text": "完整回复"}, "b"),
            (ConversationEventKind.DONE, {}, "c"),
        ],
    )

    assert fact["message"]["content"] == "完整回复"


async def test_list_events_replays_by_sequence_and_reports_terminal() -> None:
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    append = AppendTurnEvents(conversations, chat)  # type: ignore[arg-type]
    await append.execute(
        agent_id=1,
        batch_id="turn-c-4",
        events=[
            (ConversationEventKind.DELTA, {"text": "a"}, "1"),
            (ConversationEventKind.DELTA, {"text": "b"}, "2"),
        ],
    )

    partial = await ListTurnEvents(conversations).execute(
        agent_id=1, batch_id="turn-c-4", after_sequence=1
    )
    assert [item["sequence"] for item in partial["items"]] == [2]
    assert partial["finished"] is False

    await append.execute(
        agent_id=1,
        batch_id="turn-c-4",
        events=[(ConversationEventKind.DONE, {"text": "ab"}, "3")],
    )

    tail = await ListTurnEvents(conversations).execute(
        agent_id=1, batch_id="turn-c-4", after_sequence=99
    )
    assert tail["items"] == []
    assert tail["finished"] is True  # 断线重连读到空切片也能收尾

async def test_cli_session_roundtrip_per_agent_and_cli() -> None:
    from app.agent.application.turns import GetCliSession, SetCliSession

    repo = FakeConversationRepo()
    setter = SetCliSession(repo)  # type: ignore[arg-type]
    getter = GetCliSession(repo)  # type: ignore[arg-type]

    assert (await getter.execute(agent_id=1, cli="claude"))["session_id"] == ""

    await setter.execute(agent_id=1, cli="claude", session_id="sid-a")
    await setter.execute(agent_id=1, cli="codex", session_id="sid-b")
    assert (await getter.execute(agent_id=1, cli="claude"))["session_id"] == "sid-a"
    assert (await getter.execute(agent_id=1, cli="codex"))["session_id"] == "sid-b"
    # 降级：传空串清掉，不影响其它 CLI
    await setter.execute(agent_id=1, cli="claude", session_id="")
    assert (await getter.execute(agent_id=1, cli="claude"))["session_id"] == ""
    assert (await getter.execute(agent_id=1, cli="codex"))["session_id"] == "sid-b"


async def test_cancel_writes_single_cancel_event_and_is_idempotent() -> None:
    repo = FakeConversationRepo()
    await claim_batch(repo, agent_id=1, batch_id="turn-c1")
    use_case = RequestTurnCancel(repo)  # type: ignore[arg-type]

    first = await use_case.execute(agent_id=1, batch_id="turn-c1")
    second = await use_case.execute(agent_id=1, batch_id="turn-c1")

    assert first == {"batch_id": "turn-c1", "cancelled": True, "reason": "requested"}
    # 重复点：source_event_id 幂等，不会写第二条
    assert second["cancelled"] is False
    assert second["reason"] == "already_requested"
    assert [e.kind for e in repo.events].count(ConversationEventKind.CANCEL) == 1


async def test_cancel_rejects_batch_of_another_agent() -> None:
    """切换会话带过来的旧 batch：以当前 agent 身份取消必须被拒，且不写事件。"""
    repo = FakeConversationRepo()
    await claim_batch(repo, agent_id=4, batch_id="turn-foreign")

    with pytest.raises(Conflict) as excinfo:
        await RequestTurnCancel(repo).execute(  # type: ignore[arg-type]
            agent_id=3, batch_id="turn-foreign"
        )

    assert excinfo.value.code == "turn.batch_mismatch"
    assert excinfo.value.http_status == 409
    assert ConversationEventKind.CANCEL not in [e.kind for e in repo.events]


async def test_cancel_expired_batch_is_noop() -> None:
    """过期 batch（轮次已轮换 / 库里已无凭据）幂等忽略，不再报 batch_mismatch。

    旧 listener 轮换后还会拿着上一轮的 batch 发回执；平台规则唤醒的
    `turn-run-{run_id}` 在写出第一条事件前库里也没有归属凭据——都是正常时序，
    不是越权，所以不抛错、不写事件、也不建会话。
    """
    repo = FakeConversationRepo()

    first = await RequestTurnCancel(repo).execute(agent_id=3, batch_id="turn-expired")  # type: ignore[arg-type]
    second = await RequestTurnCancel(repo).execute(agent_id=3, batch_id="turn-expired")  # type: ignore[arg-type]

    assert first == {"batch_id": "turn-expired", "cancelled": False, "reason": "expired"}
    assert second == first
    assert repo.events == []
    assert repo.conversations == {}


async def test_get_turn_cancel_expired_batch_is_not_finished() -> None:
    """过期 batch 的轮询同样幂等；但不能报 finished，否则 listener 会把新轮跳过。"""
    repo = FakeConversationRepo()

    fact = await GetTurnCancel(repo).execute(agent_id=3, batch_id="turn-expired")  # type: ignore[arg-type]

    assert fact == {"batch_id": "turn-expired", "cancelled": False, "finished": False}
    assert repo.events == []
    assert repo.conversations == {}


async def test_cancel_after_done_is_noop() -> None:
    repo = FakeConversationRepo()
    await AppendTurnEvents(repo, FakeChatRepo()).execute(  # type: ignore[arg-type]
        agent_id=1,
        batch_id="turn-c2",
        events=[(ConversationEventKind.DONE, {"text": "答完了"}, "run:done1")],
    )

    fact = await RequestTurnCancel(repo).execute(agent_id=1, batch_id="turn-c2")  # type: ignore[arg-type]

    assert fact["cancelled"] is False
    assert fact["reason"] == "finished"
    assert ConversationEventKind.CANCEL not in [e.kind for e in repo.events]


async def test_get_turn_cancel_reflects_request() -> None:
    repo = FakeConversationRepo()
    await claim_batch(repo, agent_id=1, batch_id="turn-c3")
    await claim_batch(repo, agent_id=1, batch_id="turn-c4")
    check = GetTurnCancel(repo)  # type: ignore[arg-type]
    assert (await check.execute(agent_id=1, batch_id="turn-c3"))["cancelled"] is False

    await RequestTurnCancel(repo).execute(agent_id=1, batch_id="turn-c3")  # type: ignore[arg-type]

    assert (await check.execute(agent_id=1, batch_id="turn-c3"))["cancelled"] is True
    # 别的 batch 不受影响
    assert (await check.execute(agent_id=1, batch_id="turn-c4"))["cancelled"] is False


async def test_get_turn_cancel_rejects_batch_of_another_agent() -> None:
    """listener 以当前 agent 身份轮询别的 agent 的 batch：409，不返回状态。"""
    repo = FakeConversationRepo()
    await claim_batch(repo, agent_id=4, batch_id="turn-foreign")

    with pytest.raises(Conflict) as excinfo:
        await GetTurnCancel(repo).execute(  # type: ignore[arg-type]
            agent_id=3, batch_id="turn-foreign"
        )

    assert excinfo.value.code == "turn.batch_mismatch"


async def test_get_turn_cancel_stops_applying_once_the_batch_finished() -> None:
    """cancel 是对「某一次执行」的指令，不是 batch 的永久标记（item 168）。

    这个 batch 一旦落过终态（done/error），那条 cancel 已经消费过；此时若因为重投
    又起了一次执行，它不属于被取消的「这一次」，不该在 1.4 秒内被同一个旧 cancel 杀掉
    再写一条「已中断（用户取消）」——线上同一条中断被回放 4 次就是这么来的。
    """
    repo = FakeConversationRepo()
    await claim_batch(repo, agent_id=1, batch_id="turn-c5")
    await RequestTurnCancel(repo).execute(agent_id=1, batch_id="turn-c5")  # type: ignore[arg-type]
    conversation = await repo.get_or_create_conversation(agent_id=1)

    await repo.append_events(
        conversation_id=conversation.id,
        batch_id="turn-c5",
        events=[(ConversationEventKind.ERROR, {"message": "已中断（用户取消）"}, "run-1:error")],
    )

    fact = await GetTurnCancel(repo).execute(agent_id=1, batch_id="turn-c5")  # type: ignore[arg-type]

    assert fact == {"batch_id": "turn-c5", "cancelled": False, "finished": True}


async def test_turn_end_closes_tool_calls_that_never_reported_a_result() -> None:
    """收尾兜底：adapter 只发了 `tool_call`、没回 `tool_call_update`，turn 结束时补终态。

    真实故障（2026-11-24 codex ACP）：`mcp__ashare-arena__startup` 只有一帧
    `status=pending` 的 `tool_call`，之后既没有 update 也没有迟到事件；前端按
    `call_id` 配对，这张卡永远转圈。
    """
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    use_case = AppendTurnEvents(conversations, chat)  # type: ignore[arg-type]
    batch = "turn-tool-1"
    source = "run-9:tool_call:mcp_startup.ashare-arena.9e4f42a3"

    await use_case.execute(
        agent_id=1,
        batch_id=batch,
        events=[
            (
                ConversationEventKind.TOOL_CALL,
                {
                    "call_id": "mcp_startup.ashare-arena.9e4f42a3",
                    "name": "mcp__ashare-arena__startup",
                    "kind": "mcp",
                    "status": "pending",
                },
                source,
            ),
        ],
    )
    fact = await use_case.execute(
        agent_id=1,
        batch_id=batch,
        events=[(ConversationEventKind.DONE, {"text": "在线"}, "run-9:done")],
    )

    kinds = [item["kind"] for item in fact["stored"]]
    assert "tool_result" in kinds
    # 兜底必须排在 done 之前：SSE 发出终态就 end 关流，补在后面 live 流投递不到
    assert kinds.index("tool_result") < kinds.index("done")
    result = next(item for item in fact["stored"] if item["kind"] == "tool_result")
    assert result["payload"]["call_id"] == "mcp_startup.ashare-arena.9e4f42a3"
    assert result["payload"]["status"] == "error"  # 没见过结果 ≠ 成功
    assert result["payload"]["unreported"] is True
    assert "未收到" in result["payload"]["content"]
    assert result["source_event_id"] == (
        "run-9:tool_result:mcp_startup.ashare-arena.9e4f42a3:turn_end"
    )

    # 幂等：重投同一批 done 不会再补第二条（source_event_id 去重）
    replay = await use_case.execute(
        agent_id=1,
        batch_id=batch,
        events=[(ConversationEventKind.DONE, {"text": "在线"}, "run-9:done")],
    )
    assert replay["count"] == 0
    fallbacks = [
        event
        for event in conversations.events
        if event.kind == ConversationEventKind.TOOL_RESULT
        and event.payload.get("unreported")
    ]
    assert len(fallbacks) == 1
    assert fallbacks[0].source_event_id.endswith(":turn_end")


async def test_turn_end_keeps_tool_calls_that_already_have_a_result() -> None:
    """正常路径不许被兜底污染：已完成/失败的工具调用不再补终态事件。"""
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    use_case = AppendTurnEvents(conversations, chat)  # type: ignore[arg-type]
    batch = "turn-tool-2"

    await use_case.execute(
        agent_id=1,
        batch_id=batch,
        events=[
            (
                ConversationEventKind.TOOL_CALL,
                {"call_id": "t1", "name": "quote", "status": "running"},
                "run-1:tool_call:t1",
            ),
            (
                ConversationEventKind.TOOL_RESULT,
                {"call_id": "t1", "status": "ok", "content": "五档"},
                "run-1:tool_result:t1:result",
            ),
            (
                ConversationEventKind.TOOL_CALL,
                {"call_id": "t2", "name": "order", "status": "pending"},
                "run-1:tool_call:t2",
            ),
            (
                ConversationEventKind.TOOL_RESULT,
                {"call_id": "t2", "status": "error", "content": "余额不足"},
                "run-1:tool_result:t2:result",
            ),
        ],
    )
    fact = await use_case.execute(
        agent_id=1,
        batch_id=batch,
        events=[(ConversationEventKind.ERROR, {"message": "已中断（用户取消）"}, "run-1:error")],
    )

    assert [item["kind"] for item in fact["stored"]] == ["error"]
    assert not any(event.payload.get("unreported") for event in conversations.events)


async def test_turn_end_ignores_tool_calls_wiped_by_reset() -> None:
    """`reset` 之前那次执行的工具调用不算数（续用会话失败重跑），不该被补终态。"""
    chat = FakeChatRepo()
    conversations = FakeConversationRepo()
    use_case = AppendTurnEvents(conversations, chat)  # type: ignore[arg-type]
    batch = "turn-tool-3"

    await use_case.execute(
        agent_id=1,
        batch_id=batch,
        events=[
            (
                ConversationEventKind.TOOL_CALL,
                {"call_id": "stale", "name": "quote", "status": "pending"},
                "run-1:tool_call:stale",
            ),
            (ConversationEventKind.RESET, {"text": ""}, "run-1:reset"),
            (
                ConversationEventKind.TOOL_CALL,
                {"call_id": "fresh", "name": "quote", "status": "pending"},
                "run-1:tool_call:fresh",
            ),
        ],
    )
    fact = await use_case.execute(
        agent_id=1,
        batch_id=batch,
        events=[(ConversationEventKind.DONE, {"text": "重跑完成"}, "run-1:done")],
    )

    closed = [
        item["payload"]["call_id"] for item in fact["stored"] if item["kind"] == "tool_result"
    ]
    assert closed == ["fresh"]
