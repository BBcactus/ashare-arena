"""消息正文控制字符防护（item 124 · `#325` 乱码）。

覆盖三层：
1. 纯函数：C0/DEL/C1/双向控制符/零宽字符拒绝，中文、emoji（含 ZWJ）、markdown 反引号放行；
2. 用例入口：单聊/群聊、用户/agent 四个写入口都抛 400 且**调用前不落库**；
3. turn 物化链路：listener 批量重投没有 HTTP 调用方，降级为清洗 + 告警而不是 400。
"""
from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.agent.application.chat import AppendAgentReply, SendDirective
from app.agent.application.content_guard import (
    ContentHasControlChars,
    ensure_plain_text,
    first_invisible_char,
    strip_invisible_chars,
)
from app.agent.application.rooms import AppendRoomAgentReply, SendRoomMessage
from app.agent.application.turns import AppendTurnEvents
from app.agent.domain.models import ConversationEventKind
from app.shared.kernel.errors import DomainError

NOW = datetime(2026, 11, 24, 9, 30, tzinfo=UTC)


# ---------------------------------------------------------------- 纯函数


@pytest.mark.parametrize("char", ["\x00", "\x07", "\x1b", "\x0c", "\x7f", "\x9b"])
def test_c0_del_c1_are_rejected(char: str) -> None:
    with pytest.raises(ContentHasControlChars) as excinfo:
        ensure_plain_text(f"已配置成功{char}请查收")
    assert excinfo.value.code == "chat.content_control_chars"
    assert excinfo.value.http_status == 400
    assert excinfo.value.detail["codepoint"] == f"U+{ord(char):04X}"


@pytest.mark.parametrize("char", ["\u200b", "\u202e", "\u2066", "\ufeff"])
def test_zero_width_and_bidi_controls_are_rejected(char: str) -> None:
    with pytest.raises(ContentHasControlChars):
        ensure_plain_text(f"正常文本{char}继续")


def test_chinese_emoji_markdown_pass() -> None:
    text = (
        "已配置成功（MCP + 技能 + listener）\n\n"
        "```powershell\n.\\install-listener.ps1 -Action status\n```\n"
        "看 `online=True`，再发 `@阿戊` 试试 👨‍👩‍👧‍👦 ✅\r\n"
        "缩进\t制表符也允许。"
    )
    ensure_plain_text(text)
    assert first_invisible_char(text) is None
    # 清洗版对合法文本原样返回
    assert strip_invisible_chars(text) == (text, 0)


def test_strip_removes_controls_and_keeps_allowed_whitespace() -> None:
    cleaned, removed = strip_invisible_chars("配置\x1b成功\x07\n\t下一行\u200b")
    assert cleaned == "配置成功\n\t下一行"
    assert removed == 3


# ---------------------------------------------------------------- 写入口


class SpyChatRepo:
    """任何写库调用都记下来：断言异常发生在调用之前。"""

    def __init__(self) -> None:
        self.writes: list[tuple] = []

    async def ensure_chat_message(self, **kwargs):
        self.writes.append(("ensure_chat_message", kwargs))
        raise AssertionError("不应落库")

    async def create_chat_message(self, **kwargs):
        self.writes.append(("create_chat_message", kwargs))
        raise AssertionError("不应落库")


class SpyEvents:
    def __init__(self) -> None:
        self.events: list = []

    async def execute(self, event):
        self.events.append(event)
        raise AssertionError("不应投事件")


class BareRoomRepo:
    """写入口的校验在 `_load_room` 之前，任何方法被调用都说明顺序错了。"""

    def __getattr__(self, name):
        raise AssertionError(f"不应调用房间仓储方法 {name}")


@pytest.mark.asyncio
async def test_send_directive_rejects_control_chars_before_any_write() -> None:
    repo, events = SpyChatRepo(), SpyEvents()
    with pytest.raises(ContentHasControlChars) as excinfo:
        await SendDirective(repo, events).execute(
            agent_id=7, content="已配置成功（\x07 反引号被转义）", client_message_id="c-1"
        )
    assert excinfo.value.http_status == 400
    assert repo.writes == [] and events.events == []


@pytest.mark.asyncio
async def test_append_agent_reply_rejects_control_chars_before_any_write() -> None:
    repo = SpyChatRepo()
    with pytest.raises(ContentHasControlChars):
        await AppendAgentReply(repo).execute(agent_id=7, content="进度\x1b[31m完成")
    assert repo.writes == []


@pytest.mark.asyncio
async def test_send_room_message_rejects_control_chars_before_repo() -> None:
    with pytest.raises(ContentHasControlChars):
        await SendRoomMessage(BareRoomRepo(), SpyEvents()).execute(
            room_id=1, owner_user_id=1, user_id=1, content="配置\x00成功"
        )


@pytest.mark.asyncio
async def test_append_room_agent_reply_rejects_control_chars_before_repo() -> None:
    with pytest.raises(ContentHasControlChars):
        await AppendRoomAgentReply(BareRoomRepo()).execute(
            room_id=1, agent_id=7, content="配置\x1b成功"
        )


@pytest.mark.asyncio
async def test_http_entry_is_a_400_domain_error() -> None:
    """路由层按 `http_status` 转 HTTP：异常类本身必须是 400，而不是 422/500。"""
    exc = ContentHasControlChars("x", detail={"codepoint": "U+0000"})
    assert isinstance(exc, DomainError)
    assert exc.http_status == 400
    assert exc.to_payload()["code"] == "chat.content_control_chars"


# ---------------------------------------------------------------- turn 物化


class FakeConversations:
    def __init__(self) -> None:
        self.conversation = SimpleNamespace(id=11)

    async def get_or_create_conversation(self, *, agent_id: int):
        return self.conversation

    async def append_events(self, *, conversation_id: int, batch_id: str, events):
        return []

    async def list_events(self, **kwargs):
        return []


class RecordingChatRepo:
    def __init__(self) -> None:
        self.contents: list[str] = []

    async def ensure_chat_message(self, *, agent_id, role, content, batch_id, meta):
        self.contents.append(content)
        return SimpleNamespace(id=99, content=content, created_at=NOW), True


@pytest.mark.asyncio
async def test_turn_done_text_is_cleaned_not_rejected(caplog) -> None:
    repo = RecordingChatRepo()
    use = AppendTurnEvents(FakeConversations(), repo)
    fact = await use.execute(
        agent_id=7,
        batch_id="turn-c9",
        events=[(ConversationEventKind.DONE, {"text": "已配置\x1b成功\x07"}, "evt-1")],
    )
    # 没有 HTTP 调用方可以接 400：清洗后落库，并留下告警便于追客户端
    assert repo.contents == ["已配置成功"]
    assert fact["message"]["content"] == "已配置成功"
    assert any("不可见字符" in record.getMessage() for record in caplog.records)
