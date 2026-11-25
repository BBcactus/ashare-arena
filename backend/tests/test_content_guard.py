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
    cli_event_summary,
    ensure_plain_text,
    first_invisible_char,
    fold_cli_event_text,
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


# ---------------------------------------------------------------- CLI 原始事件（item 223）


HOOK_EVENT = (
    '{"type":"system","subtype":"hook_started","hook_id":"df8a58c1-0e0e-4d1e-9a54-2bd4a1d0a1f7",'
    '"hook_name":"SessionStart:resume","hook_event":"SessionStart","uuid":"13918fec-4bb6-4c01-b5d3-4a2d0a5f2a11"}'
)
#: 老 listener 按 4000 字截断后落库的真实形状：JSON 不完整，末尾停在 mcp 工具名中间
TRUNCATED_HOOK_EVENT = (
    '{"type":"system","subtype":"hook_started","hook_id":"df8a58c1-0e0e-4d1e-9a54-2bd4a1d0a1f7",'
    '"hook_name":"SessionStart:resume","hook_event":"SessionStart","uuid":"13918fec-4bb6-4c01-b5d3-4a2d0a5f2a11",'
    '"session_id":"9e0d1c58-2d3b-4a1c-8e3f-5c7a1b2d3e4f","cwd":"D:/projects/ashare-arena",'
    '"tool_name":"mcp__ashare-arena__playbook_update","mcp_'
)


def test_cli_hook_event_is_folded_to_one_line() -> None:
    assert cli_event_summary(HOOK_EVENT) == "系统钩子 SessionStart:resume（原始事件已省略）"
    text, folded = fold_cli_event_text(f"  {HOOK_EVENT}\n")
    assert folded is True
    assert "{" not in text and "hook_id" not in text


def test_truncated_cli_event_is_still_recognized() -> None:
    assert len(TRUNCATED_HOOK_EVENT) >= 200
    summary = cli_event_summary(TRUNCATED_HOOK_EVENT)
    assert summary is not None
    assert "系统钩子 SessionStart:resume" in summary
    assert "截断" in summary


def test_jsonl_of_cli_events_is_folded_as_a_batch() -> None:
    text = f"{HOOK_EVENT}\n{HOOK_EVENT}"
    assert cli_event_summary(text) == "CLI 原始事件 2 条（正文已省略）"


#: 库里那条真实脏数据（chat_message id=455）的形状：JSONL 多行事件，末行被 [:4000] 切断
TRUNCATED_HOOK_JSONL = (
    f"{HOOK_EVENT}\n{HOOK_EVENT}\n"
    '{"type":"system","subtype":"init","session_id":"9e0d1c58-2d3b-4a1c-8e3f-5c7a1b2d3e4f",'
    '"cwd":"D:/projects/ashare-arena","tools":["Read","Write","mcp_'
)


def test_truncated_jsonl_folds_even_when_the_tail_line_is_cut() -> None:
    # 老 listener 的 [:4000] 从中间切开，末行 json 一定 parse 不了，不能因此放弃折叠
    assert (
        cli_event_summary(TRUNCATED_HOOK_JSONL)
        == "CLI 原始事件 3 条，末条被截断（正文已省略）"
    )


def test_jsonl_with_prose_tail_is_not_folded() -> None:
    assert cli_event_summary(f"{HOOK_EVENT}\n这就是我想说的") is None


def test_truncated_middle_line_breaks_the_batch() -> None:
    # 只有末行允许不完整：中间行不完整说明这段不是纯事件流，宁可原样保留
    assert cli_event_summary(f"{TRUNCATED_HOOK_EVENT}\n{HOOK_EVENT}") is None


def test_system_event_without_hook_name_uses_subtype_label() -> None:
    assert (
        cli_event_summary('{"type":"system","subtype":"init","session_id":"s-1"}')
        == "系统事件 system:init（原始事件已省略）"
    )


@pytest.mark.parametrize(
    "text",
    [
        # 正常回复：散文里贴 JSON 不能被折叠
        '行情快照：\n```json\n{"type":"system","subtype":"init"}\n```\n如上。',
        # 业务 JSON：有 type 也有 subtype，但不是 CLI 事件
        '{"type":"order","subtype":"filled","symbol":"600000","qty":100}',
        # 没有 CLI 特征字段
        '{"symbol":"600000","price":10.5}',
        # JSON 数组
        '[{"type":"system","subtype":"init"}]',
        # 太短的截断（多半是用户手打的半截 JSON，不该当成事件行）
        '{"type":"system","subtype":"hook_st',
        # 多行里混了散文：不是纯 JSONL，也不是单行截断
        '{"type":"system","subtype":"init"}\n这里是我要说的话',
        "普通回复，什么都不含。",
    ],
)
def test_normal_content_is_not_folded(text: str) -> None:
    assert cli_event_summary(text) is None
    assert fold_cli_event_text(text) == (text, False)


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
async def test_turn_materialization_folds_cli_event_json(caplog) -> None:
    """适配器把原始事件当正文时，落库前换成人话，用户气泡里不再出现一屏 JSON。"""
    repo = RecordingChatRepo()
    use = AppendTurnEvents(FakeConversations(), repo)
    fact = await use.execute(
        agent_id=7,
        batch_id="turn-c10",
        events=[(ConversationEventKind.DONE, {"text": TRUNCATED_HOOK_EVENT}, "evt-1")],
    )
    assert repo.contents == ["系统钩子 SessionStart:resume（原始事件已截断，正文不再展开）"]
    assert fact["message"]["content"] == repo.contents[0]
    assert any("CLI 原始事件" in record.getMessage() for record in caplog.records)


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
