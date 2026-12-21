"""ACP 动态会话轮换（item 203）：判据 / 交接摘要 / 轮次边界执行 / 服务端标记。

锁的行为口径：

- 判据是**累计吞吐**（`input + cache_read + output` 逐轮累加），默认阈值 200M，
  `ARENA_ACP_ROTATE_TOKENS=0` 关闭自动轮换；agent 主动请求优先于阈值。
- 脏记录（时间异常/计数为负）不轮换——轮换是省上下文，不该因为一条坏记录切会话。
- 轮换只在**轮次边界**（daemon 的复用闸）执行：归档旧记录 → 清 `acp:<cli>` → 新开，
  新会话第一轮 prompt 末尾带交接摘要；进行中的轮次不受影响。
- 服务端只登记标记（`ra`/`rr`），不做任何会话操作。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from app.agent.application.acp_sessions import (
    ConsumeSessionRotate,
    GetAcpReuse,
    RequestSessionRotate,
    decode_history,
    history_key,
    session_store_key,
)
from app.agent.listener.acp.session_reuse import (
    DEFAULT_HANDOFF_TURNS,
    DEFAULT_ROTATE_TOKENS,
    SessionRecord,
    build_handoff_summary,
    decode_record,
    encode_record,
    format_tokens,
    handoff_turns,
    owner_scope_key,
    rotate_tokens,
    rotate_verdict,
    session_key,
    workdir_key,
)
from tests.test_acp_session_reuse import (
    _ITEM,
    _daemon,
    _done_payload,
    _fake_acp,
    _result,
    _seeded_client,
)
from tests.test_acp_sessions import AGENT, FakeConversations, record

NOW = 1_800_000_000.0


def _record(**over: object) -> SessionRecord:
    base: dict[str, object] = {
        "session_id": "sess-old",
        "workdir": workdir_key("/tmp/agent-7"),
        "ended_at": NOW,
        "stop_reason": "end_turn",
    }
    base.update(over)
    return SessionRecord(**base)  # type: ignore[arg-type]


# ---------------------------------------------------------------- 纯函数：阈值


def test_rotate_threshold_defaults_and_env_override() -> None:
    assert rotate_tokens({}) == DEFAULT_ROTATE_TOKENS == 200_000_000
    assert rotate_tokens({"ARENA_ACP_ROTATE_TOKENS": "250000000"}) == 250_000_000
    # 允许写科学计数法；负数按 0（关闭自动轮换）
    assert rotate_tokens({"ARENA_ACP_ROTATE_TOKENS": "2.5e8"}) == 250_000_000
    assert rotate_tokens({"ARENA_ACP_ROTATE_TOKENS": "0"}) == 0
    assert rotate_tokens({"ARENA_ACP_ROTATE_TOKENS": "-5"}) == 0
    # 配错按默认，不因为一个 typo 把保险丝拆了
    assert rotate_tokens({"ARENA_ACP_ROTATE_TOKENS": "abc"}) == DEFAULT_ROTATE_TOKENS


def test_handoff_turn_count_is_clamped() -> None:
    assert handoff_turns({}) == DEFAULT_HANDOFF_TURNS == 8
    assert handoff_turns({"ARENA_ACP_HANDOFF_TURNS": "3"}) == 3
    assert handoff_turns({"ARENA_ACP_HANDOFF_TURNS": "0"}) == 0
    assert handoff_turns({"ARENA_ACP_HANDOFF_TURNS": "-2"}) == 0
    # 服务端 /chat/messages 的 limit 上限是 50（item 223）
    assert handoff_turns({"ARENA_ACP_HANDOFF_TURNS": "9999"}) == 50
    assert handoff_turns({"ARENA_ACP_HANDOFF_TURNS": "abc"}) == DEFAULT_HANDOFF_TURNS


def test_format_tokens_is_human_readable() -> None:
    assert format_tokens(0) == "0"
    assert format_tokens(1234) == "1234"
    assert format_tokens(10_000) == "1.0万"
    assert format_tokens(210_000_000) == "2.1e8"


# ---------------------------------------------------------------- 纯函数：判据


def test_rotate_verdict_keeps_small_conversation() -> None:
    """30~100M 都算小对话：不到阈值继续复用。"""
    assert rotate_verdict(_record(total_tokens=99_000_000), threshold=200_000_000, now=NOW) == ""
    assert rotate_verdict(_record(total_tokens=0), threshold=200_000_000, now=NOW) == ""


def test_rotate_verdict_triggers_at_and_above_threshold() -> None:
    assert (
        rotate_verdict(_record(total_tokens=1001), threshold=1000, now=NOW)
        == "累计 1001 ≥ 阈值 1000"
    )
    # 恰好等于也算到点（保险丝是「≥」）
    assert "≥" in rotate_verdict(_record(total_tokens=1000), threshold=1000, now=NOW)
    assert "2.1e8" in rotate_verdict(
        _record(total_tokens=210_000_000), threshold=200_000_000, now=NOW
    )


def test_rotate_verdict_prefers_agent_request() -> None:
    verdict = rotate_verdict(
        _record(total_tokens=1, rotate_requested_at=NOW - 5, rotate_reason="换话题"),
        threshold=200_000_000,
        now=NOW,
    )
    assert verdict == "agent 请求：换话题"
    # 没写原因也给一个能读的理由
    assert (
        rotate_verdict(_record(rotate_requested_at=NOW - 5), threshold=200_000_000, now=NOW)
        == "agent 请求"
    )


def test_rotate_verdict_agent_request_wins_over_threshold() -> None:
    verdict = rotate_verdict(
        _record(
            total_tokens=999_999_999, rotate_requested_at=NOW - 1, rotate_reason="旧上下文干扰"
        ),
        threshold=1000,
        now=NOW,
    )
    assert verdict == "agent 请求：旧上下文干扰"


def test_rotate_verdict_threshold_zero_disables_auto_rotation_only() -> None:
    huge = _record(total_tokens=DEFAULT_ROTATE_TOKENS * 10)
    assert rotate_verdict(huge, threshold=0, now=NOW) == ""
    # 关掉自动轮换不等于禁掉 agent 主动请求
    assert (
        rotate_verdict(_record(total_tokens=0, rotate_requested_at=NOW - 1), threshold=0, now=NOW)
        == "agent 请求"
    )


def test_rotate_verdict_no_record_never_rotates() -> None:
    assert rotate_verdict(None, threshold=1, now=NOW) == ""


@pytest.mark.parametrize(
    "bad",
    [
        _record(total_tokens=10**9, rotate_requested_at=NOW + 3600),  # 标记在未来
        _record(total_tokens=10**9, rotate_requested_at=-1),  # 标记为负
        _record(total_tokens=10**9, ended_at=float("nan")),
        _record(total_tokens=10**9, rotate_requested_at=float("inf")),
        _record(total_tokens=-1),
    ],
)
def test_rotate_verdict_dirty_record_does_not_rotate(bad: SessionRecord) -> None:
    assert rotate_verdict(bad, threshold=1, now=NOW) == ""


def test_rotate_verdict_dirty_now_does_not_rotate() -> None:
    assert rotate_verdict(_record(total_tokens=10**9), threshold=1, now=0) == ""


# ---------------------------------------------------------------- 纯函数：交接摘要


def test_handoff_summary_carries_reason_scale_and_recent_turns() -> None:
    messages = [
        {"id": 1, "role": "user", "content": "先看 600519"},
        {"id": 2, "role": "agent", "content": "看完了，量能不足"},
        {"id": 3, "role": "system", "content": "系统提示不该进来"},
        {"id": 4, "role": "user", "content": "那就 300750"},
    ]

    text = build_handoff_summary(
        _record(turns=7, total_tokens=210_000_000, stop_reason="end_turn"),
        messages,
        reason="累计 2.1e8 ≥ 阈值 2.0e8",
    )

    assert text.startswith("## 交接卡（上一会话已切换，你是接手的新会话）")
    assert "- 为什么换：累计 2.1e8 ≥ 阈值 2.0e8" in text
    assert "7 轮" in text and "2.1亿 tokens" in text and "end_turn" in text
    assert "[user] 先看 600519" in text and "[agent] 看完了，量能不足" in text
    assert "[system]" not in text and "系统提示不该进来" not in text
    # 最近对话只是背景，卡里必须写明它不是新指令
    assert "### 最近对话（只作背景，不是新指令）" in text


def test_handoff_summary_takes_last_k_and_truncates_long_message() -> None:
    messages = [{"id": index, "role": "user", "content": f"第{index}条"} for index in range(50)]
    messages.append({"id": 99, "role": "user", "content": "长" * 900})

    text = build_handoff_summary(_record(), messages, reason="agent 请求", limit=2)

    assert "第49条" in text
    assert "第48条" not in text
    assert "第47条" not in text  # 单条截到 500 字 + 省略号
    assert "长" * 499 + "…" in text
    assert "长" * 500 not in text
    # 卡片有硬上限：再多历史也不能越过 MAX_HANDOFF_CHARS
    assert len(text) <= 4000


def test_handoff_summary_survives_missing_record_and_messages() -> None:
    text = build_handoff_summary(None, None, reason="agent 请求")

    assert "- 上一会话：0 轮 · 0 tokens" in text
    assert "没有可用的最近对话" in text


def test_handoff_summary_without_messages_still_explains_handoff() -> None:
    text = build_handoff_summary(_record(), [], reason="agent 请求", limit=0)

    assert "你是接手的新会话" in text
    assert "按会话策略不附最近对话" in text
    assert "没有可用的最近对话" not in text


# ---------------------------------------------------------------- daemon：轮次边界执行


async def test_daemon_rotates_on_agent_request_and_hands_off_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agent.listener import daemon as listener_mod

    client = _seeded_client(
        tmp_path,
        turns=3,
        total_tokens=12_000,
        rotate_requested_at=time.time() - 5,
        rotate_reason="话题换了",
        # 归属一致才允许把上一会话的私聊带进交接卡（跨 owner 不复制）
        owner_scope=owner_scope_key(None, ""),
    )
    old_raw = client.sessions[session_key("claude")]
    client.messages = [
        {"id": 1, "role": "user", "content": "旧话题的开头"},
        {"id": 2, "role": "agent", "content": "旧话题的结论"},
    ]
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(listener_mod, "run_acp_streaming", _fake_acp(calls, [_result(tokens=50)]))

    outcome = await listener._run_session(_ITEM)

    assert outcome is not None and outcome.outcome == "acted"
    # 不复用旧会话：按新会话说 full prompt，并把交接摘要接在整份上下文之后
    assert calls[0]["resume_session_id"] == ""
    assert calls[0]["prompt"].count("## 交接卡（上一会话已切换，你是接手的新会话）") == 1
    assert calls[0]["prompt"].index("## 收尾（必须）") < calls[0]["prompt"].index(
        "## 交接卡（上一会话已切换，你是接手的新会话）"
    )
    assert "agent 请求：话题换了" in calls[0]["prompt"]
    assert "[user] 旧话题的开头" in calls[0]["prompt"]
    # 旧记录先归档到 history，再清 acp 键（顺序与 /new 一致）
    history = decode_history(client.sessions[history_key("claude")])
    assert [item["session_id"] for item in history] == ["sess-old"]
    assert client.session_keys[:2] == [history_key("claude"), session_key("claude")]
    assert _done_payload(client)["timing"]["acp_session_reused"] is False
    assert any(
        event.get("payload", {}).get("message") == "会话轮换：agent 请求：话题换了"
        for _, event in client.batches
        if event.get("kind") == "progress"
    )
    # 新会话记录从零累计，轮换标记不跟着走（否则会无限轮换）
    stored = decode_record(client.sessions[session_key("claude")])
    assert stored is not None
    assert stored.session_id == "sess-new" and stored.turns == 1
    assert stored.total_tokens == 50 and stored.rotate_requested_at == 0.0
    assert stored.rotate_request_id == ""
    assert client.sessions[history_key("claude")] != old_raw


async def test_daemon_keeps_rotation_request_when_new_session_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新会话没跑成：不能消费请求，也不能把旧记录清掉——下一轮还要重试。"""
    from app.agent.listener import daemon as listener_mod

    client = _seeded_client(
        tmp_path,
        turns=3,
        total_tokens=12_000,
        rotate_requested_at=time.time() - 5,
        rotate_request_id="req-keep",
        rotate_reason="话题换了",
        owner_scope=owner_scope_key(None, ""),
    )
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp([], [_result(exit_code=1, session_id="", stderr="新会话没起来")]),
    )

    await listener._run_session(_ITEM)

    stored = decode_record(client.sessions[session_key("claude")])
    assert stored is not None
    assert stored.session_id == "sess-old"
    assert stored.rotate_request_id == "req-keep"
    assert stored.rotate_requested_at > 0
    # 没跑起来就没有「成功消费」这回事
    assert client.consumed_rotates == []


async def test_concurrent_rotate_request_survives_the_new_session_writeback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """本轮运行期间到达的新请求不能被旧记录覆盖；旧请求消费、新请求留给下一轮。"""
    from app.agent.listener import daemon as listener_mod

    client = _seeded_client(
        tmp_path,
        turns=3,
        total_tokens=12_000,
        rotate_requested_at=time.time() - 5,
        rotate_request_id="req-old",
        rotate_reason="旧请求",
        owner_scope=owner_scope_key(None, ""),
    )
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    new_at = time.time() - 1

    async def fake(**kwargs):
        # 模拟本轮 run 期间 MCP 又写了一条请求（服务端 CAS 只清旧请求）
        current = decode_record(client.sessions[session_key("claude")])
        assert current is not None
        client.sessions[session_key("claude")] = encode_record(
            SessionRecord(
                session_id=current.session_id,
                workdir=current.workdir,
                ended_at=current.ended_at,
                stop_reason=current.stop_reason,
                turns=current.turns,
                total_tokens=current.total_tokens,
                rotate_requested_at=new_at,
                rotate_reason="新请求",
                rotate_request_id="req-new",
            )
        )
        await kwargs["on_text"]("ok")
        return _result(tokens=5)

    monkeypatch.setattr(listener_mod, "run_acp_streaming", fake)

    await listener._run_session(_ITEM)

    assert [item["request_id"] for item in client.consumed_rotates] == ["req-old"]
    stored = decode_record(client.sessions[session_key("claude")])
    assert stored is not None
    # 新会话本身从零累计，但并发到达的请求要带过去，下一轮还会换
    assert stored.session_id == "sess-new"
    assert stored.rotate_request_id == "req-new"
    assert stored.rotate_reason == "新请求", client.sessions[session_key("claude")]
    assert abs(stored.rotate_requested_at - new_at) < 0.001


async def test_writeback_merges_request_that_arrives_after_consume_reread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """消费后重读与写回之间到达的新请求不能被盲写覆盖。

    这里把新请求卡在第一次 CAS 写回时注入：第一次 CAS 必须失败，daemon 重读、
    合并后再写，最终新记录既带新会话也带未执行的新请求。
    """
    from app.agent.listener import daemon as listener_mod

    client = _seeded_client(
        tmp_path,
        turns=3,
        total_tokens=12_000,
        rotate_requested_at=time.time() - 5,
        rotate_request_id="req-old",
        rotate_reason="旧请求",
        owner_scope=owner_scope_key(None, ""),
    )
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    new_at = time.time() - 1
    calls = 0
    original_cas = client.set_cli_session_cas

    async def racing_cas(cli: str, session_id: str, *, expected: str, batch_id: str = ""):
        nonlocal calls
        calls += 1
        if calls == 1:
            current = decode_record(client.sessions[cli])
            assert current is not None
            client.sessions[cli] = encode_record(
                SessionRecord(
                    session_id=current.session_id,
                    workdir=current.workdir,
                    ended_at=current.ended_at,
                    stop_reason=current.stop_reason,
                    turns=current.turns,
                    total_tokens=current.total_tokens,
                    rotate_requested_at=new_at,
                    rotate_reason="新请求",
                    rotate_request_id="req-new",
                )
            )
            return False
        return await original_cas(cli, session_id, expected=expected, batch_id=batch_id)

    client.set_cli_session_cas = racing_cas  # type: ignore[method-assign]
    monkeypatch.setattr(listener_mod, "run_acp_streaming", _fake_acp([], [_result(tokens=5)]))

    await listener._run_session(_ITEM)

    assert calls == 2
    stored = decode_record(client.sessions[session_key("claude")])
    assert stored is not None
    assert stored.session_id == "sess-new"
    assert stored.rotate_request_id == "req-new"
    assert stored.rotate_reason == "新请求"
    assert abs(stored.rotate_requested_at - new_at) < 0.001


async def test_set_cli_session_cas_does_not_write_history_on_conflict() -> None:
    from app.agent.application.turns import SetCliSession

    conversations = FakeConversations()
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-1")
    fresh = encode_record(_record(session_id="sess-2"))

    applied = await SetCliSession(conversations).execute(
        agent_id=AGENT, cli="acp:claude", session_id=fresh, expected=record("sess-1")
    )
    assert applied["applied"] is True
    assert conversations.sessions[(AGENT, "acp:claude")] == fresh

    stale = await SetCliSession(conversations).execute(
        agent_id=AGENT, cli="acp:claude", session_id=fresh, expected=record("sess-1")
    )
    assert stale["applied"] is False
    assert conversations.sessions[(AGENT, "acp:claude")] == fresh
    # 冲突时不追加历史：否则 `/resume` 会重复列出同一条会话
    history = decode_history(conversations.sessions[(AGENT, "acp:claude:history")])
    assert [item["session_id"] for item in history] == ["sess-2"]


async def test_daemon_rotates_when_total_crosses_configured_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agent.listener import daemon as listener_mod

    client = _seeded_client(tmp_path, turns=9, total_tokens=2_000)
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(listener_mod, "run_acp_streaming", _fake_acp(calls, [_result(tokens=1)]))
    monkeypatch.setenv("ARENA_ACP_ROTATE_TOKENS", "1000")

    await listener._run_session(_ITEM)

    assert calls[0]["resume_session_id"] == ""
    assert "累计 2000 ≥ 阈值 1000" in calls[0]["prompt"]


async def test_daemon_threshold_zero_keeps_reusing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agent.listener import daemon as listener_mod

    client = _seeded_client(tmp_path, total_tokens=10**9)
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(calls, [_result(reused=True, session_id="sess-old", tokens=5)]),
    )
    monkeypatch.setenv("ARENA_ACP_ROTATE_TOKENS", "0")

    await listener._run_session(_ITEM)

    assert calls[0]["resume_session_id"] == "sess-old"
    stored = decode_record(client.sessions[session_key("claude")])
    assert stored is not None and stored.session_id == "sess-old"
    assert stored.total_tokens == 10**9 + 5


async def test_daemon_dirty_record_rotates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """标记在未来 = 脏记录：继续复用，不归档、不清会话。"""
    from app.agent.listener import daemon as listener_mod

    client = _seeded_client(
        tmp_path, total_tokens=10, rotate_requested_at=time.time() + 3600, rotate_reason="脏"
    )
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(calls, [_result(reused=True, session_id="sess-old", tokens=1)]),
    )

    await listener._run_session(_ITEM)

    assert calls[0]["resume_session_id"] == "sess-old"
    assert history_key("claude") not in client.session_keys


# ---------------------------------------------------------------- 服务端：标记登记


async def test_server_records_rotate_request_without_touching_session() -> None:
    conversations = FakeConversations()
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-1", turns=4, total=12_000)

    fact = await RequestSessionRotate(conversations).execute(
        agent_id=AGENT, cli="claude", reason="  话题  换了  ", now=NOW
    )

    assert fact["applied"] is True
    assert fact["session_id"] == "sess-1" and fact["turns"] == 4
    assert fact["rotate_reason"] == "话题 换了"
    raw = conversations.sessions[(AGENT, "acp:claude")]
    assert len(raw) <= 200
    data = json.loads(raw)
    assert data["s"] == "sess-1" and data["ra"] == NOW
    assert data["rr"] == "话题 换了"
    # 会话本身原样保留：换新由 listener 在轮次边界做
    assert decode_record(raw) is not None
    assert decode_record(raw).session_id == "sess-1"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("cli", "reuse", "seeded", "expect"),
    [
        (None, True, True, "未绑定执行端"),
        ("openhands", True, True, "非 ACP 传输"),
        ("claude", False, True, "会话复用已关闭"),
        ("claude", True, False, "没有可轮换的会话记录"),
    ],
)
async def test_server_declines_when_rotation_makes_no_sense(
    cli: str | None, reuse: bool, seeded: bool, expect: str
) -> None:
    conversations = FakeConversations()
    conversations.reuse = reuse
    if seeded:
        conversations.sessions[(AGENT, "acp:claude")] = record("sess-1")

    fact = await RequestSessionRotate(conversations).execute(agent_id=AGENT, cli=cli, reason="换")

    assert fact["applied"] is False
    assert expect in fact["reason"]
    if seeded:
        assert (AGENT, "acp:claude") in conversations.sessions  # 什么都没写坏


async def test_server_get_reuse_exposes_current_session_progress() -> None:
    conversations = FakeConversations()
    conversations.sessions[(AGENT, "acp:claude")] = json.dumps(
        {
            "s": "sess-1",
            "d": "a" * 40,
            "t": NOW,
            "r": "end_turn",
            "n": 6,
            "u": 80_000,
            "c": 210_000_000,
            "ra": NOW,
            "rr": "换话题",
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )

    fact = await GetAcpReuse(conversations).execute(agent_id=AGENT, cli="claude")

    current = fact["current"]
    assert current is not None
    assert current["session_id"] == "sess-1"
    assert current["turns"] == 6 and current["total_tokens"] == 210_000_000
    assert current["rotate_requested"] is True and current["rotate_reason"] == "换话题"
    assert current["ended_at"].startswith("2027-")  # epoch → ISO


async def test_server_get_reuse_without_record_has_no_current() -> None:
    conversations = FakeConversations()

    fact = await GetAcpReuse(conversations).execute(agent_id=AGENT, cli="claude")

    assert fact["current"] is None
    assert fact["supported"] is True
    # 非 ACP CLI 不读记录
    other = await GetAcpReuse(conversations).execute(agent_id=AGENT, cli="openhands")
    assert other["supported"] is False and other["current"] is None


async def test_set_cli_session_does_not_nest_history_keys() -> None:
    """`acp:<cli>:history` 本身以 `acp:` 开头，不能再归档成 `...:history:history`。"""
    from app.agent.application.turns import SetCliSession

    conversations = FakeConversations()

    await SetCliSession(conversations).execute(
        agent_id=AGENT, cli=history_key("claude"), session_id='[{"raw":"x","b":""}]'
    )

    assert (AGENT, "acp:claude:history:history") not in conversations.sessions


async def test_rotate_request_is_idempotent_and_consumed_once() -> None:
    """同一 request_id 重复投递不重复登记；成功后消费掉，重启也不会再切一次。"""
    conversations = FakeConversations()
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-1", turns=2)
    request = RequestSessionRotate(conversations)
    consume = ConsumeSessionRotate(conversations)

    first = await request.execute(
        agent_id=AGENT, cli="claude", reason="换话题", request_id="req-1", now=NOW
    )
    again = await request.execute(
        agent_id=AGENT, cli="claude", reason="换话题", request_id="req-1", now=NOW + 999
    )

    assert first["applied"] is True and again.get("duplicate") is True
    # 重复投递不覆盖时间：listener 按它做 CAS，覆盖会让消费误判
    assert json.loads(conversations.sessions[(AGENT, "acp:claude")])["ra"] == NOW

    consumed = await consume.execute(
        agent_id=AGENT, cli="claude", request_id="req-1", requested_at=NOW
    )
    assert consumed["consumed"] is True
    data = json.loads(conversations.sessions[(AGENT, "acp:claude")])
    assert "ra" not in data and "rr" not in data
    # rq 留作「最近已应用」：同一请求重投不再激活轮换，但会明确告诉调用方 duplicate
    replayed = await request.execute(
        agent_id=AGENT, cli="claude", reason="换话题", request_id="req-1", now=NOW + 1000
    )
    assert replayed["applied"] is True and replayed["duplicate"] is True
    assert "ra" not in json.loads(conversations.sessions[(AGENT, "acp:claude")])


async def test_anonymous_rotate_request_gets_internal_token_and_is_consumed_once() -> None:
    """不带 request_id 的请求也生成内部号：能登记，也能被 listener 消费一次。"""
    conversations = FakeConversations()
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-1")
    request = RequestSessionRotate(conversations)
    consume = ConsumeSessionRotate(conversations)

    first = await request.execute(agent_id=AGENT, cli="claude", reason="换话题", now=NOW)
    assert first["applied"] is True and first["duplicate"] is False
    token = first["request_id"]
    assert token and len(token) == 16

    # 第二个匿名请求是不同内部号：不会被当成重复请求吞掉
    second = await request.execute(
        agent_id=AGENT, cli="claude", reason="再换", now=NOW + 1
    )
    assert second["applied"] is True and second["duplicate"] is False
    assert second["request_id"] != token

    consumed = await consume.execute(
        agent_id=AGENT, cli="claude", request_id=second["request_id"], requested_at=NOW + 1
    )
    assert consumed["consumed"] is True
    # 同一内部号只消费一次
    replay = await consume.execute(
        agent_id=AGENT, cli="claude", request_id=second["request_id"], requested_at=NOW + 1
    )
    assert replay["consumed"] is False


async def test_concurrent_newer_rotate_request_is_not_consumed() -> None:
    """旧请求消费时发现记录已被更新请求覆盖 → 保留新请求，下一轮再切一次。"""
    conversations = FakeConversations()
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-1")
    request = RequestSessionRotate(conversations)
    consume = ConsumeSessionRotate(conversations)

    await request.execute(
        agent_id=AGENT, cli="claude", reason="旧请求", request_id="req-old", now=NOW
    )
    await request.execute(
        agent_id=AGENT, cli="claude", reason="新请求", request_id="req-new", now=NOW + 1
    )

    stale = await consume.execute(
        agent_id=AGENT, cli="claude", request_id="req-old", requested_at=NOW
    )
    assert stale["consumed"] is False
    data = json.loads(conversations.sessions[(AGENT, "acp:claude")])
    assert data["rq"] == "req-new" and data["rr"] == "新请求"

    latest = await consume.execute(
        agent_id=AGENT, cli="claude", request_id="req-new", requested_at=NOW + 1
    )
    assert latest["consumed"] is True


async def test_rotate_is_line_scoped_and_never_leaks_to_default_line() -> None:
    """房间线的请求只写房间线的记录；默认线（私聊）不动。"""
    conversations = FakeConversations()
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-dm")
    conversations.sessions[(AGENT, "acp:claude:room:12")] = record("sess-room")

    fact = await RequestSessionRotate(conversations).execute(
        agent_id=AGENT,
        cli="claude",
        reason="房间换话题",
        request_id="req-room",
        line="room:12",
        now=NOW,
    )

    assert fact["applied"] is True
    assert "ra" not in json.loads(conversations.sessions[(AGENT, "acp:claude")])
    room = json.loads(conversations.sessions[(AGENT, "acp:claude:room:12")])
    assert room["ra"] == NOW and room["rr"] == "房间换话题"

    consumed = await ConsumeSessionRotate(conversations).execute(
        agent_id=AGENT, cli="claude", request_id="req-room", requested_at=NOW, line="room:12"
    )
    assert consumed["consumed"] is True
    assert "ra" not in json.loads(conversations.sessions[(AGENT, "acp:claude:room:12")])


async def test_rotate_is_refused_when_real_transport_is_cli() -> None:
    """最近一次真实传输是 CLI：没有 ACP 会话可换，不能假成功。"""

    class CliConversations(FakeConversations):
        async def latest_prompt_transport(self, *, agent_id: int) -> str:
            return "cli"

    conversations = CliConversations()
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-1")

    fact = await RequestSessionRotate(conversations).execute(
        agent_id=AGENT, cli="claude", reason="换"
    )

    assert fact["applied"] is False
    assert "CLI 传输" in fact["reason"]
    assert "ra" not in json.loads(conversations.sessions[(AGENT, "acp:claude")])


async def test_consume_refuses_non_acp_or_invalid_line() -> None:
    conversations = FakeConversations()
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-1")

    non_acp = await ConsumeSessionRotate(conversations).execute(agent_id=AGENT, cli="openhands")
    invalid = await ConsumeSessionRotate(conversations).execute(
        agent_id=AGENT, cli="claude", request_id="x", line="../../etc"
    )

    assert non_acp["consumed"] is False and "非 ACP" in non_acp["reason"]
    assert invalid["consumed"] is False and "会话线" in invalid["reason"]


async def test_duplicate_rotate_request_is_idempotent_even_after_consume() -> None:
    """重试/重发同一个 request_id：只登记一次；消费后再投也不重新激活。"""
    conversations = FakeConversations()
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-1")
    request = RequestSessionRotate(conversations)
    consume = ConsumeSessionRotate(conversations)

    first = await request.execute(
        agent_id=AGENT, cli="claude", reason="换", request_id="req-1", now=NOW
    )
    again = await request.execute(
        agent_id=AGENT, cli="claude", reason="换", request_id="req-1", now=NOW + 999
    )
    assert first["applied"] is True and again["duplicate"] is True
    assert json.loads(conversations.sessions[(AGENT, "acp:claude")])["ra"] == NOW

    consumed = await consume.execute(
        agent_id=AGENT, cli="claude", request_id="req-1", requested_at=NOW
    )
    assert consumed["consumed"] is True
    replayed = await request.execute(agent_id=AGENT, cli="claude", reason="换", request_id="req-1")
    assert replayed["duplicate"] is True
    assert "ra" not in json.loads(conversations.sessions[(AGENT, "acp:claude")])


async def test_newer_request_wins_and_is_not_consumed_by_the_older_one() -> None:
    conversations = FakeConversations()
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-1")
    request = RequestSessionRotate(conversations)
    consume = ConsumeSessionRotate(conversations)

    await request.execute(agent_id=AGENT, cli="claude", request_id="req-old", now=NOW)
    newer = await request.execute(agent_id=AGENT, cli="claude", request_id="req-new", now=NOW + 5)
    assert newer["duplicate"] is False

    stale = await consume.execute(
        agent_id=AGENT, cli="claude", request_id="req-old", requested_at=NOW
    )
    assert stale["consumed"] is False
    data = json.loads(conversations.sessions[(AGENT, "acp:claude")])
    assert data["ra"] == NOW + 5 and data["rq"] == "req-new"

    current = await consume.execute(
        agent_id=AGENT, cli="claude", request_id="req-new", requested_at=NOW + 5
    )
    assert current["consumed"] is True


async def test_rotate_is_line_scoped_so_a_room_request_cannot_reset_dm() -> None:
    conversations = FakeConversations()
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-dm")
    conversations.sessions[(AGENT, session_store_key("claude", "room:12"))] = record("sess-room")

    fact = await RequestSessionRotate(conversations).execute(
        agent_id=AGENT, cli="claude", line="room:12", request_id="req-room", now=NOW
    )

    assert fact["applied"] is True and fact["line"] == "room:12"
    assert (
        json.loads(conversations.sessions[(AGENT, session_store_key("claude", "room:12"))])["ra"]
        == NOW
    )
    assert "ra" not in json.loads(conversations.sessions[(AGENT, "acp:claude")])


async def test_rotate_declines_when_real_transport_is_cli() -> None:
    """记录还在、但最近提示词实际走 CLI：没有 ACP 会话可换，不能假成功。"""
    conversations = FakeConversations()
    conversations.sessions[(AGENT, "acp:claude")] = record("sess-1")

    async def _cli_transport(*, agent_id: int) -> str:
        return "cli"

    conversations.latest_prompt_transport = _cli_transport  # type: ignore[attr-defined]

    fact = await RequestSessionRotate(conversations).execute(
        agent_id=AGENT, cli="claude", request_id="req-1", now=NOW
    )

    assert fact["applied"] is False and "CLI 传输" in fact["reason"]
    assert "ra" not in json.loads(conversations.sessions[(AGENT, "acp:claude")])


# ---------------------------------------------------------------- item 534：独立轮换意图短键


def _near_cap_record(
    length: int,
    *,
    session_id: str = "sess-boundary",
    workdir: str | None = None,
    rebuild_key: str = "rk:turn-1",
) -> str:
    """构造一条刚好 `length` 字符（196–198）的合法 ACP 记录。"""
    base_kwargs = {
        "session_id": session_id,
        "workdir": workdir or workdir_key("/tmp/agent-7"),
        "ended_at": NOW,
        "stop_reason": "end_turn",
        "turns": 4,
        "rebuild_key": rebuild_key,
    }
    raw = encode_record(SessionRecord(**base_kwargs))  # type: ignore[arg-type]
    delta = length - len(raw)
    assert delta >= 0 and delta <= 150
    padded = SessionRecord(**{**base_kwargs, "rebuild_key": rebuild_key + "x" * delta})  # type: ignore[arg-type]
    out = encode_record(padded)
    assert len(out) == length
    assert decode_record(out) is not None
    return out


@pytest.mark.parametrize("length", [196, 197, 198])
async def test_request_rotate_registers_on_near_cap_record_without_touching_it(
    length: int,
) -> None:
    """196–198 字符记录不再因「放不下 ra/rr/rq」拒绝：意图写独立短键，记录原样保留。"""
    from app.agent.application.acp_sessions import (
        decode_rotate_intent,
        rotate_intent_key,
    )

    conversations = FakeConversations()
    raw = _near_cap_record(length)
    conversations.sessions[(AGENT, "acp:claude")] = raw

    fact = await RequestSessionRotate(conversations).execute(
        agent_id=AGENT,
        cli="claude",
        reason="  话题   换了  ",
        request_id="req-long",
        now=NOW,
    )

    assert fact["applied"] is True and fact["duplicate"] is False
    assert fact["session_id"] == "sess-boundary"
    assert fact["rotate_requested_at"].startswith("2027-")
    assert fact["rotate_reason"] == "话题 换了"
    # 记录一个字节都不能动（不截断 opaque session id / workdir / 其他字段）
    assert conversations.sessions[(AGENT, "acp:claude")] == raw
    intent = decode_rotate_intent(conversations.sessions[(AGENT, rotate_intent_key("claude"))])
    assert intent is not None
    assert intent["rotate_requested_at"] == NOW
    assert intent["rotate_reason"] == "话题 换了"
    assert intent["rotate_request_id"] == "req-long"

    # 下一轮边界（新 listener 经快照/消费）只切一次
    consumed = await ConsumeSessionRotate(conversations).execute(
        agent_id=AGENT,
        cli="claude",
        request_id="req-long",
        requested_at=NOW,
    )
    assert consumed["consumed"] is True
    assert conversations.sessions[(AGENT, "acp:claude")] == raw
    memory = decode_rotate_intent(conversations.sessions[(AGENT, rotate_intent_key("claude"))])
    assert memory is not None
    assert memory["rotate_requested_at"] == 0.0
    assert memory["rotate_request_id"] == "req-long"

    # 重复投递同一请求：幂等，不复活轮换
    replay = await RequestSessionRotate(conversations).execute(
        agent_id=AGENT,
        cli="claude",
        reason="话题 换了",
        request_id="req-long",
        now=NOW + 99,
    )
    assert replay["applied"] is True and replay["duplicate"] is True
    assert (
        decode_rotate_intent(conversations.sessions[(AGENT, rotate_intent_key("claude"))])[
            "rotate_requested_at"
        ]
        == 0.0
    )


async def test_near_cap_rotate_stays_line_scoped_and_consume_isolated() -> None:
    from app.agent.application.acp_sessions import (
        decode_rotate_intent,
        rotate_intent_key,
    )

    conversations = FakeConversations()
    dm_raw = _near_cap_record(196, session_id="sess-dm")
    room_raw = _near_cap_record(197, session_id="sess-room")
    conversations.sessions[(AGENT, "acp:claude")] = dm_raw
    conversations.sessions[(AGENT, session_store_key("claude", "room:12"))] = room_raw

    fact = await RequestSessionRotate(conversations).execute(
        agent_id=AGENT,
        cli="claude",
        reason="房间换话题",
        request_id="req-room",
        line="room:12",
        now=NOW,
    )

    assert fact["applied"] is True and fact["line"] == "room:12"
    assert (AGENT, rotate_intent_key("claude")) not in conversations.sessions
    assert (
        decode_rotate_intent(
            conversations.sessions[(AGENT, rotate_intent_key("claude", "room:12"))]
        )["rotate_requested_at"]
        == NOW
    )
    assert conversations.sessions[(AGENT, "acp:claude")] == dm_raw
    assert conversations.sessions[(AGENT, session_store_key("claude", "room:12"))] == room_raw

    consumed = await ConsumeSessionRotate(conversations).execute(
        agent_id=AGENT,
        cli="claude",
        request_id="req-room",
        requested_at=NOW,
        line="room:12",
    )
    assert consumed["consumed"] is True
    assert (AGENT, rotate_intent_key("claude")) not in conversations.sessions
    assert conversations.sessions[(AGENT, session_store_key("claude", "room:12"))] == room_raw


async def test_retired_intent_does_not_repeat_rotation_after_consume_failure() -> None:
    """消费回执丢失但新记录已带请求号：权威解析识别「已应用」，不再切第二次。"""
    from app.agent.application.acp_sessions import (
        encode_rotate_intent,
        resolve_rotate_intent,
        rotate_intent_key,
    )

    conversations = FakeConversations()
    new_record = json.loads(record("sess-new"))
    new_record["rq"] = "req-long"
    new_raw = json.dumps(new_record, ensure_ascii=False, separators=(",", ":"))
    conversations.sessions[(AGENT, "acp:claude")] = new_raw
    # 意图仍停在待处理（消费接口没成功）
    conversations.sessions[(AGENT, rotate_intent_key("claude"))] = encode_rotate_intent(
        NOW, "换话题", "req-long"
    )
    from app.agent.application.acp_sessions import decode_session

    resolved = resolve_rotate_intent(
        conversations.sessions[(AGENT, rotate_intent_key("claude"))],
        decode_session(new_raw),
    )
    assert resolved["source"] == "intent"
    assert resolved["pending"] is False and resolved["applied"] is True
    assert resolved["rotate_requested_at"] == 0.0
    # prompt 快照传的是 listener dataclass（不是 dict），同样要识别已应用
    from app.agent.listener.acp.session_reuse import SessionRecord

    resolved_obj = resolve_rotate_intent(
        conversations.sessions[(AGENT, rotate_intent_key("claude"))],
        SessionRecord(
            session_id="sess-new",
            workdir="d",
            ended_at=NOW,
            stop_reason="end_turn",
            rotate_request_id="req-long",
        ),
    )
    assert resolved_obj["applied"] is True and resolved_obj["pending"] is False

    # 记录暂时读不到（空串/读失败）不能把待处理误判为已兑现
    unresolved = resolve_rotate_intent(encode_rotate_intent(NOW, "换话题", "req-long"), None)
    assert unresolved["pending"] is True and unresolved["applied"] is False


async def test_protocol2_listener_rotates_once_on_next_boundary_for_near_cap_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """记录 198 字符且没有 ra 镜像：protocol2 快照带意图元数据，listener 下一轮只切一次。"""
    from dataclasses import replace

    from app.agent.application.acp_sessions import (
        decode_rotate_intent,
        encode_rotate_intent,
        resolve_rotate_intent,
        rotate_intent_key,
    )
    from app.agent.listener.acp.session_reuse import session_reuse_decision
    from app.agent.listener.session_policy import SessionPolicy
    from tests.test_acp_session_reuse import ReuseClient

    class Protocol2Client(ReuseClient):
        async def report_delivery(self, run_id, body):
            return {"ok": True}

        async def issued_prompt(self, run_id, inputs):
            self.issued_inputs.append(inputs)
            raw = self.sessions.get(session_key("claude"), "")
            rec = decode_record(raw)
            intent_raw = self.sessions.get(rotate_intent_key("claude"), "")
            view = (
                None
                if rec is None
                else {
                    "rotate_requested_at": rec.rotate_requested_at,
                    "rotate_reason": rec.rotate_reason,
                    "rotate_request_id": rec.rotate_request_id,
                }
            )
            rot = resolve_rotate_intent(intent_raw, view)
            pending_at = 0.0
            pending_id = ""
            decision_rec = rec
            if rec is not None and rot["source"] == "intent":
                pending_at = rot["rotate_requested_at"] if rot["pending"] else 0.0
                pending_id = rot["rotate_request_id"]
                decision_rec = replace(
                    rec,
                    rotate_requested_at=pending_at,
                    rotate_reason=rot["rotate_reason"] if rot["pending"] else "",
                    rotate_request_id=pending_id or rec.rotate_request_id,
                )
            reason = rotate_reason = ""
            if decision_rec is not None:
                reason, rotate_reason = session_reuse_decision(
                    decision_rec,
                    rebuild_key="rk:turn-1",
                    workdir=decision_rec.workdir,
                    now=time.time(),
                    policy=SessionPolicy(),
                    allow_rotate=True,
                )
            return {
                "snapshot_id": "snap-1",
                "run_id": run_id,
                "rebuild_key": "rk:turn-1",
                "event_cursor": "ev-1",
                "local_tools_allowed": True,
                "allow_web": False,
                "session_policy": {},
                "owner_user_id": "",
                "rotate_protocol": 2,
                "session_decision": {
                    "reason": reason,
                    "rotate_reason": rotate_reason,
                    "reuse_hit": bool(rec) and not reason,
                    "rotate_requested_at": round(pending_at, 3),
                    "rotate_request_id": pending_id,
                },
                "config_version": "cfg-1",
                "system": "SYS-IDENTITY",
                "full": {"inline": "FULL-INLINE", "user": "FULL-USER"},
                "resume": {"inline": "RESUME-INLINE", "user": "RESUME-USER"},
            }

        async def consume_session_rotate(self, *, request_id="", requested_at=0.0, line=""):
            self.consumed_rotates.append(
                {"request_id": request_id, "requested_at": requested_at, "line": line}
            )
            key = rotate_intent_key("claude", line)
            intent = decode_rotate_intent(self.sessions.get(key, ""))
            if (
                intent is None
                or intent["rotate_requested_at"] <= 0
                or (request_id and intent["rotate_request_id"] != request_id)
            ):
                return {"consumed": False}
            memory = encode_rotate_intent(request_id=intent["rotate_request_id"] or request_id)
            self.sessions[key] = memory
            return {"consumed": True}

    from app.agent.listener import daemon as listener_mod

    client = Protocol2Client()
    client.issued_inputs = []
    acp_workdir = workdir_key(tmp_path / "agent-d51d9b8e-4a3b-4733-9f2c-000000000007")
    raw = _near_cap_record(198, workdir=acp_workdir)
    client.sessions[session_key("claude")] = raw
    client.sessions[rotate_intent_key("claude")] = encode_rotate_intent(NOW, "换话题", "req-long")
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    monkeypatch.setattr(listener_mod, "memory_sync_enabled", lambda: False)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(calls, [_result(session_id="sess-new", reused=False, tokens=7)]),
    )
    item = {
        **_ITEM,
        "origin": "scheduler",
        "access": "held",
        "requires_snapshot": True,
    }

    outcome = await listener._run_session(item)

    assert outcome is not None and outcome.outcome == "acted"
    assert len(calls) == 1
    assert not calls[0].get("resume_session_id")
    assert client.issued_inputs[0]["rotate_protocol"] == 2
    assert client.consumed_rotates == [{"request_id": "req-long", "requested_at": NOW, "line": ""}]
    stored_raw = client.sessions[session_key("claude")]
    stored = decode_record(stored_raw)
    assert stored is not None
    assert stored.session_id == "sess-new"
    assert stored.rotate_requested_at == 0.0 and stored.rotate_reason == ""
    assert stored.rotate_request_id == "req-long"
    assert (
        decode_rotate_intent(client.sessions[rotate_intent_key("claude")])["rotate_requested_at"]
        == 0.0
    )

    # 第二轮：意图已是幂等记忆、新记录带 rq → 复用新会话，不再轮换/消费
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(calls, [_result(session_id="sess-new", reused=True, tokens=5)]),
    )
    second = await listener._run_session({**item, "session_id": "wake:92", "run_id": 47})

    assert second is not None and second.outcome == "acted"
    assert len(calls) == 2
    assert calls[1]["resume_session_id"] == "sess-new"
    assert len(client.consumed_rotates) == 1
