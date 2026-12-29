"""chat 原生指令（`/new`、`/resume`）与会话历史的单测（item 202）。

这里锁的是行为口径，不是实现细节：

- `/new` 同时清 ACP 记录与 CLI 裸键，并把当前记录归档进历史（脏记录不高频崩）；
- `/resume` 列表带时间/轮数/吞吐/首条摘要，恢复是**原样写回** listener 的记录；
- 进行中的轮次不切会话；未知指令拒绝；历史超上限淘汰最旧、重复写幂等。

记录格式以 listener `session_reuse.encode_record` 为准，这里手写同形状的 JSON，
格式真要改时两侧测试会一起红。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.agent.application.acp_sessions import (
    ACP_REUSE_CLIS,
    HISTORY_LIMIT,
    ListAcpSessions,
    ResetAcpSession,
    ResumeAcpSession,
    decode_history,
    decode_rotate_intent,
    decode_session,
    encode_rotate_intent,
    history_key,
    parse_chat_command,
    rotate_intent_key,
    upsert_history,
)
from app.agent.application.session_settings import NEW_SESSION_REASON
from app.agent.application.turns import GetCliSession, SetCliSession

AGENT = 7


def record(
    session_id: str,
    *,
    turns: int = 2,
    total: int = 12_000,
    context: int = 3120,
    ended_at: float | None = None,
) -> str:
    """listener `encode_record` 的同形状输出（紧凑 JSON，键 s/d/t/r/n/u/c）。"""
    return json.dumps(
        {
            "s": session_id,
            "d": "a" * 40,
            "t": ended_at if ended_at is not None else 1_800_000_000.0,
            "r": "end_turn",
            "n": turns,
            "u": context,
            "c": total,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


class FakeConversations:
    def __init__(self) -> None:
        self.sessions: dict[tuple[int, str], str] = {}
        self.reuse = True
        self.open_batch: dict | None = None
        self.last_batch = ""
        self.text_by_batch: dict[str, str] = {}
        self.last_switch: dict | None = None

    async def get_cli_session(self, *, agent_id: int, cli: str) -> str:
        return self.sessions.get((agent_id, cli), "")

    async def set_cli_session(self, *, agent_id: int, cli: str, session_id: str) -> None:
        if session_id:
            self.sessions[(agent_id, cli)] = session_id
        else:
            self.sessions.pop((agent_id, cli), None)

    async def compare_and_set_cli_session(
        self,
        *,
        agent_id: int,
        cli: str,
        expected: str,
        session_id: str,
    ) -> bool:
        if self.sessions.get((agent_id, cli), "") != expected:
            return False
        if session_id:
            self.sessions[(agent_id, cli)] = session_id
        else:
            self.sessions.pop((agent_id, cli), None)
        return True

    async def get_acp_reuse_enabled(self, *, agent_id: int) -> bool:
        return self.reuse

    async def set_acp_reuse_enabled(self, *, agent_id: int, enabled: bool) -> None:
        self.reuse = enabled

    async def latest_open_batch(self, *, agent_id: int) -> dict | None:
        return self.open_batch

    async def latest_batch_id(self, *, agent_id: int) -> str:
        return self.last_batch

    async def get_session_settings(self, *, agent_id: int) -> dict:
        return {"policy": {}, "reuse_enabled": self.reuse, "last_switch": self.last_switch}

    async def set_session_last_switch(self, *, agent_id: int, info: dict | None) -> None:
        self.last_switch = info


class FakeChat:
    def __init__(self, conversations: FakeConversations) -> None:
        self.conversations = conversations

    async def user_text_for_batch(self, *, agent_id: int, batch_id: str) -> str:
        return self.conversations.text_by_batch.get(batch_id, "")


def make() -> tuple[FakeConversations, ListAcpSessions, ResetAcpSession, ResumeAcpSession]:
    conversations = FakeConversations()
    return (
        conversations,
        ListAcpSessions(conversations, FakeChat(conversations)),
        ResetAcpSession(conversations),
        ResumeAcpSession(conversations),
    )


# ---------------------------------------------------------------- /new


async def test_new_clears_both_keys_and_archives_current_record() -> None:
    conversations, _, reset, _ = make()
    raw = record("sess-1", turns=3)
    conversations.sessions[(AGENT, "acp:claude")] = raw
    conversations.sessions[(AGENT, "claude")] = "cli-resume-id"
    conversations.last_batch = "turn-abc"

    fact = await reset.execute(agent_id=AGENT, cli="claude")

    assert fact["applied"] is True
    assert fact["archived"] is True
    assert await conversations.get_cli_session(agent_id=AGENT, cli="acp:claude") == ""
    # CLI 传输的裸键也要清：`/new` 对用户是同一个语义
    assert await conversations.get_cli_session(agent_id=AGENT, cli="claude") == ""
    history = decode_history(
        await conversations.get_cli_session(agent_id=AGENT, cli=history_key("claude"))
    )
    assert [item["session_id"] for item in history] == ["sess-1"]
    assert history[0]["batch_id"] == "turn-abc"
    # 下一轮 prompt 靠这条一次性标记知道「换过会话」，否则清空记录后无从判断。
    assert conversations.last_switch is not None
    assert conversations.last_switch["reason"] == NEW_SESSION_REASON
    assert conversations.last_switch["mode"] == "new"


async def test_new_without_usable_record_still_clears() -> None:
    conversations, _, reset, _ = make()
    conversations.sessions[(AGENT, "acp:claude")] = "{not json"
    conversations.sessions[(AGENT, "claude")] = "cli-resume-id"

    fact = await reset.execute(agent_id=AGENT, cli="claude")

    assert fact["applied"] is True
    assert fact["archived"] is False
    assert await conversations.get_cli_session(agent_id=AGENT, cli="claude") == ""
    assert await conversations.get_cli_session(agent_id=AGENT, cli=history_key("claude")) == ""


async def test_new_refused_while_turn_is_running() -> None:
    conversations, _, reset, _ = make()
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-1")
    conversations.open_batch = {
        "batch_id": "turn-live",
        "last_at": datetime.now(tz=UTC),
    }

    fact = await reset.execute(agent_id=AGENT, cli="claude")

    assert fact["applied"] is False
    assert "进行" in fact["reason"]
    # 没动记录：用户中断后还能接着原会话
    assert await conversations.get_cli_session(agent_id=AGENT, cli="acp:claude") == record("sess-1")
    assert conversations.last_switch is None


async def test_stale_open_batch_does_not_block() -> None:
    conversations, _, reset, _ = make()
    conversations.open_batch = {
        "batch_id": "turn-zombie",
        "last_at": datetime.now(tz=UTC) - timedelta(minutes=30),
    }

    fact = await reset.execute(agent_id=AGENT, cli="claude")

    assert fact["applied"] is True


async def test_new_without_bound_cli_is_refused() -> None:
    _, _, reset, _ = make()
    fact = await reset.execute(agent_id=AGENT, cli=None)
    assert fact["applied"] is False
    assert "未绑定执行端" in fact["reason"]


# ---------------------------------------------------------------- /resume 列表


async def test_list_returns_time_turns_tokens_and_summary() -> None:
    conversations, listing, _, _ = make()
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-1", turns=4)
    conversations.sessions[(AGENT, history_key("claude"))] = upsert_history(
        "",
        record("sess-1", turns=4, total=9000),
        batch_id="turn-1",
    )
    conversations.sessions[(AGENT, history_key("claude"))] = upsert_history(
        conversations.sessions[(AGENT, history_key("claude"))],
        record("sess-0", turns=2, total=3000, ended_at=1_700_000_000.0),
        batch_id="turn-0",
    )
    conversations.text_by_batch["turn-1"] = "  先看一下  今天的涨停池  "

    fact = await listing.execute(agent_id=AGENT, cli="claude")

    assert fact["list"] is True
    assert fact["supported"] is True
    assert fact["limit"] == HISTORY_LIMIT
    first, second = fact["items"]
    assert first["index"] == 1
    assert first["session_id"] == "sess-0"
    assert first["current"] is False
    assert second["session_id"] == "sess-1"
    assert second["current"] is True
    assert second["turns"] == 4
    assert second["total_tokens"] == 9000
    # 空白折叠成单空格，方便列表里一行显示
    assert second["summary"] == "先看一下 今天的涨停池"


async def test_list_truncates_long_summary() -> None:
    conversations, listing, _, _ = make()
    conversations.sessions[(AGENT, history_key("claude"))] = upsert_history(
        "", record("sess-1"), batch_id="turn-1"
    )
    conversations.text_by_batch["turn-1"] = "涨" * 100

    fact = await listing.execute(agent_id=AGENT, cli="claude")

    summary = fact["items"][0]["summary"]
    assert len(summary) == 61
    assert summary.endswith("…")


async def test_list_on_non_acp_cli_says_unsupported() -> None:
    _, listing, _, _ = make()
    fact = await listing.execute(agent_id=AGENT, cli="workbuddy")
    assert fact["supported"] is False
    assert fact["items"] == []
    assert "claude" in fact["message"]


async def test_dirty_history_entries_are_dropped_not_fatal() -> None:
    conversations, listing, _, _ = make()
    raw = json.dumps(
        [
            "垃圾",
            {"raw": "{broken"},
            {"raw": record("good-1")},
            {"raw": json.dumps({"s": "no-workdir"})},
            {"raw": record("good-2")},
        ]
    )
    conversations.sessions[(AGENT, history_key("claude"))] = raw

    fact = await listing.execute(agent_id=AGENT, cli="claude")

    assert [item["session_id"] for item in fact["items"]] == ["good-1", "good-2"]


async def test_history_non_json_is_empty() -> None:
    conversations, listing, _, _ = make()
    conversations.sessions[(AGENT, history_key("claude"))] = "not json"
    fact = await listing.execute(agent_id=AGENT, cli="claude")
    assert fact["items"] == []


# ---------------------------------------------------------------- /resume 恢复


async def test_resume_by_index_writes_record_back() -> None:
    conversations, _, _, resume = make()
    raw = record("sess-old", turns=5)
    conversations.sessions[(AGENT, history_key("claude"))] = upsert_history(
        "", raw, batch_id="turn-old"
    )
    conversations.sessions[(AGENT, history_key("claude"))] = upsert_history(
        conversations.sessions[(AGENT, history_key("claude"))],
        record("sess-new", turns=1),
        batch_id="turn-new",
    )

    fact = await resume.execute(agent_id=AGENT, cli="claude", target="2")

    assert fact["applied"] is True
    assert fact["session_id"] == "sess-old"
    # 原样写回：复用闸与 session/load 由 listener 按同一份记录判断
    assert await conversations.get_cli_session(agent_id=AGENT, cli="acp:claude") == raw


async def test_resume_by_session_id_prefix() -> None:
    conversations, _, _, resume = make()
    conversations.sessions[(AGENT, history_key("claude"))] = upsert_history(
        "", record("abcdef-123"), batch_id=""
    )

    fact = await resume.execute(agent_id=AGENT, cli="claude", target="abc")

    assert fact["applied"] is True
    assert fact["session_id"] == "abcdef-123"


async def test_resume_rejects_out_of_range_and_unknown_id() -> None:
    conversations, _, _, resume = make()
    conversations.sessions[(AGENT, history_key("claude"))] = upsert_history(
        "", record("sess-1"), batch_id=""
    )

    out_of_range = await resume.execute(agent_id=AGENT, cli="claude", target="9")
    assert out_of_range["applied"] is False
    assert "9" in out_of_range["reason"]

    unknown = await resume.execute(agent_id=AGENT, cli="claude", target="zzz")
    assert unknown["applied"] is False
    assert "没有匹配" in unknown["reason"]


async def test_resume_refused_while_turn_is_running() -> None:
    conversations, _, _, resume = make()
    conversations.sessions[(AGENT, history_key("claude"))] = upsert_history(
        "", record("sess-1"), batch_id=""
    )
    conversations.open_batch = {
        "batch_id": "turn-live",
        "last_at": datetime.now(tz=UTC),
    }

    fact = await resume.execute(agent_id=AGENT, cli="claude", target="1")

    assert fact["applied"] is False
    assert await conversations.get_cli_session(agent_id=AGENT, cli="acp:claude") == ""


async def test_resume_refused_without_history() -> None:
    _, _, _, resume = make()
    fact = await resume.execute(agent_id=AGENT, cli="claude", target="1")
    assert fact["applied"] is False
    assert "暂无历史会话" in fact["reason"]


# ---------------------------------------------------------------- 记录写入 / 开关


async def test_set_cli_session_appends_history_idempotently() -> None:
    conversations, _, _, _ = make()
    raw = record("sess-1", turns=1)
    writer = SetCliSession(conversations)

    await writer.execute(agent_id=AGENT, cli="acp:claude", session_id=raw, batch_id="turn-1")
    # 同一轮的重复写入（listener 重投）不该多出一条，也不该抹掉 batch_id
    await writer.execute(agent_id=AGENT, cli="acp:claude", session_id=raw, batch_id="")

    history = decode_history(
        await conversations.get_cli_session(agent_id=AGENT, cli=history_key("claude"))
    )
    assert len(history) == 1
    assert history[0]["batch_id"] == "turn-1"


async def test_set_cli_session_keeps_room_line_history_separate() -> None:
    """room 线的记录只进自己的 `acp:<cli>:room:{id}:history`，DM 历史与记录都不动。"""
    conversations, _, _, _ = make()
    writer = SetCliSession(conversations)
    raw = record("sess-room", turns=2)
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-dm")

    await writer.execute(
        agent_id=AGENT, cli="acp:claude:room:12", session_id=raw, batch_id="room12-c1"
    )

    room_history = decode_history(
        await conversations.get_cli_session(agent_id=AGENT, cli=history_key("claude:room:12"))
    )
    assert [item["session_id"] for item in room_history] == ["sess-room"]
    assert await conversations.get_cli_session(agent_id=AGENT, cli=history_key("claude")) == ""
    assert conversations.sessions[(AGENT, "acp:claude")] == record("sess-dm")
    assert (AGENT, "acp:claude:room:12:history:history") not in conversations.sessions


async def test_history_caps_at_limit_and_evicts_oldest() -> None:
    raw = ""
    for index in range(HISTORY_LIMIT + 2):
        raw = upsert_history(raw, record(f"sess-{index}"), limit=HISTORY_LIMIT)
    history = decode_history(raw)
    assert len(history) == HISTORY_LIMIT
    assert history[0]["session_id"] == f"sess-{HISTORY_LIMIT + 1}"
    assert history[-1]["session_id"] == "sess-2"


async def test_get_cli_session_hides_record_when_switch_off() -> None:
    conversations, _, _, _ = make()
    raw = record("sess-1")
    conversations.sessions[(AGENT, "acp:claude")] = raw
    reader = GetCliSession(conversations)

    assert (await reader.execute(agent_id=AGENT, cli="acp:claude"))["session_id"] == raw
    conversations.reuse = False
    assert (await reader.execute(agent_id=AGENT, cli="acp:claude"))["session_id"] == ""
    # 记录本身还在：重开开关还能接上
    assert conversations.sessions[(AGENT, "acp:claude")] == raw


# ---------------------------------------------------------------- 指令解析


@pytest.mark.parametrize(
    ("text", "kind", "arg"),
    [
        ("/new", "new", ""),
        ("  /NEW  ", "new", ""),
        ("/resume", "resume", ""),
        ("/resume 2", "resume", "2"),
        ("/resume abc-123", "resume", "abc-123"),
    ],
)
def test_parse_accepts_supported_commands(text: str, kind: str, arg: str) -> None:
    command = parse_chat_command(text)
    assert command.kind == kind
    assert command.arg == arg


@pytest.mark.parametrize(
    "text",
    ["/new 3", "/resume 1 2", "/model gpt-5", "hello", "/"],
)
def test_parse_rejects_unknown_or_malformed(text: str) -> None:
    command = parse_chat_command(text)
    assert command.kind == "unknown"
    assert command.reason


def test_decode_session_requires_session_and_workdir() -> None:
    assert decode_session(None) is None
    assert decode_session("") is None
    assert decode_session(json.dumps({"s": "x"})) is None
    assert decode_session(json.dumps({"d": "w"})) is None
    decoded = decode_session(record("x"))
    assert decoded is not None
    assert decoded["stop_reason"] == "end_turn"
    assert decoded["turns"] == 2


def test_acp_reuse_cli_set_matches_adapter_list() -> None:
    # 与 listener `acp/transport.ACP_CLI_NAMES` 对齐；新增适配器时两边一起改
    assert ACP_REUSE_CLIS == frozenset({"claude", "codex", "dsh"})


# ---------------------------------------------------------------- 独立轮换意图键清理


async def test_new_clears_pending_rotate_intent() -> None:
    """`/new` 与清会话记录同一语义：默认线待处理的独立轮换意图键一起清掉。"""
    conversations, _, reset, _ = make()
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-1", turns=3)
    conversations.sessions[(AGENT, rotate_intent_key("claude"))] = encode_rotate_intent(
        1_800_000_000.0, "换话题", "req-1"
    )
    conversations.sessions[(AGENT, rotate_intent_key("claude", "room:12"))] = encode_rotate_intent(
        1_800_000_000.0, "房间换", "req-room"
    )

    fact = await reset.execute(agent_id=AGENT, cli="claude")

    assert fact["applied"] is True
    assert await conversations.get_cli_session(agent_id=AGENT, cli="acp:claude") == ""
    assert (
        await conversations.get_cli_session(agent_id=AGENT, cli=rotate_intent_key("claude")) == ""
    )
    # 房间线不受默认线 `/new` 影响
    room_intent = decode_rotate_intent(
        await conversations.get_cli_session(
            agent_id=AGENT, cli=rotate_intent_key("claude", "room:12")
        )
    )
    assert room_intent is not None and room_intent["rotate_requested_at"] > 0


async def test_resume_clears_pending_rotate_intent_and_keeps_memory() -> None:
    """`/resume` 选回旧会话：剥掉记录里的待处理标记，清默认线意图但留请求号记忆。"""
    conversations, _, _, resume = make()
    historical = json.loads(record("sess-old", turns=5))
    historical["ra"] = 1_800_000_000.0
    historical["rr"] = "旧话题"
    historical["rq"] = "req-old"
    raw = json.dumps(historical, ensure_ascii=False, separators=(",", ":"))
    conversations.sessions[(AGENT, history_key("claude"))] = upsert_history(
        "", raw, batch_id="turn-old"
    )
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-current", turns=2)
    conversations.sessions[(AGENT, rotate_intent_key("claude"))] = encode_rotate_intent(
        1_800_000_000.0, "换个话题", "req-new"
    )

    fact = await resume.execute(agent_id=AGENT, cli="claude", target="1")

    assert fact["applied"] is True and fact["session_id"] == "sess-old"
    restored = decode_session(await conversations.get_cli_session(agent_id=AGENT, cli="acp:claude"))
    assert restored is not None
    assert restored["session_id"] == "sess-old"
    assert restored["rotate_requested_at"] == 0.0
    assert restored["rotate_reason"] == ""
    # rq 保留为最近已应用记忆：同一请求重复投递仍识别为 duplicate
    assert restored["rotate_request_id"] == "req-old"
    intent = decode_rotate_intent(
        await conversations.get_cli_session(agent_id=AGENT, cli=rotate_intent_key("claude"))
    )
    assert intent is not None
    assert intent["rotate_requested_at"] == 0.0
    assert intent["rotate_request_id"] == "req-new"
