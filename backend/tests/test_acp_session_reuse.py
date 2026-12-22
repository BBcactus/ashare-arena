"""ACP 跨轮会话复用：记录编码 / 复用闸 / `session/list`+`session/load|resume` / daemon 落库。

策略对齐 CLI 长期续用：默认一直复用（不设空闲窗口），只有开关关掉、workdir 变了、
上轮异常收尾、显式窗口过期才新开。显式要恢复却失败（不支持/丢失/超时/协议错）是
明确终态：本轮失败、旧记录保留、绝不悄悄 `session/new`，用户显式 `/new` 再开始。
"""

from __future__ import annotations

import json
import logging
import os
import string
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.agent.domain.model_selection import MODEL_RESET_FAILED_CODE
from app.agent.listener.acp import arena_mcp_servers
from app.agent.listener.acp import transport as transport_mod
from app.agent.listener.acp.session_protocol import claude_acp_session_meta
from app.agent.listener.acp.session_reuse import (
    MODEL_STATE_MAX_CHARS,
    MODEL_STATE_REASON_NO_DEFAULT,
    MODEL_STATE_REASON_NO_RESET,
    MODEL_STATE_REASON_UNKNOWN,
    SessionRecord,
    cli_rebuild_key,
    cli_session_key,
    decode_model_state,
    decode_record,
    encode_model_state,
    encode_record,
    evaluate_model_state,
    line_key,
    model_state_key,
    reuse_enabled,
    reuse_minutes,
    reuse_verdict,
    session_digest,
    session_key,
    workdir_key,
)
from app.agent.listener.acp.transport import run_acp_streaming
from app.agent.listener.prompt import EventDelta
from app.agent.listener.runner import RunResult
from app.agent.listener.session_policy import SessionPolicy
from app.agent.listener.usage import TokenUsage
from app.shared.kernel.time import CN_TZ
from tests.listener_uuid_fixtures import AGENT_7
from tests.test_listener import FakeTurnClient, _ctx

# --- 记录编码与复用闸（纯函数）------------------------------------------------


def _record(**over: Any) -> SessionRecord:
    base = {
        "session_id": "sess-old",
        "workdir": workdir_key("/tmp/agent-d51d9b8e-4a3b-4733-9f2c-000000000007"),
        "ended_at": time.time(),
        "stop_reason": "end_turn",
    }
    base.update(over)
    return SessionRecord(**base)


def test_record_roundtrip_keeps_metadata() -> None:
    record = _record(
        ended_at=1795541491.039,
        turns=7,
        context_tokens=123_456,
        total_tokens=198_765_432,
        rotate_requested_at=1795541490.5,
        rotate_reason="上下文该换了",
    )
    raw = encode_record(record)

    assert len(raw) <= 200  # 服务端 `/cli-session` 的 session_id 字段上限
    assert decode_record(raw) == record


def test_encode_record_caps_rotate_reason() -> None:
    raw = encode_record(_record(rotate_reason="很长的原因" * 20, total_tokens=1))

    assert len(raw) <= 200
    assert decode_record(raw).rotate_reason == ("很长的原因" * 20)[:24]  # type: ignore[union-attr]


def test_decode_record_accepts_old_rows_without_new_fields() -> None:
    """老记录（只有 s/d/t/r）按 turns=0、context_tokens=0 读，升级不炸。"""
    old = '{"s":"sid","d":"hash","t":1.5,"r":"end_turn"}'

    record = decode_record(old)

    assert record is not None
    assert record.turns == 0 and record.context_tokens == 0
    assert record.total_tokens == 0 and record.rotate_requested_at == 0.0
    assert record.rotate_reason == ""


@pytest.mark.parametrize(
    "raw",
    [
        "",
        None,
        123,
        "not-json",
        "[]",
        '{"s":"","d":"x","t":1,"r":"end_turn"}',  # 会话号空
        '{"s":"sid","t":1,"r":"end_turn"}',  # 缺 workdir
        '{"s":"sid","d":"x","t":true,"r":"end_turn"}',  # bool 当时间戳
        '{"s":"sid","d":"x","t":1}',  # 缺 stop_reason
        '{"s":"sid","d":"x","t":1,"r":"end_turn","n":true}',  # 轮数写成 bool
        '{"s":"sid","d":"x","t":1,"r":"end_turn","u":-1}',  # 用量为负
        '{"s":"sid","d":"x","t":1,"r":"end_turn","c":-1}',  # 累计量为负
        '{"s":"sid","d":"x","t":1,"r":"end_turn","ra":true}',  # 轮换时间是 bool
        '{"s":"sid","d":"x","t":1,"r":"end_turn","rr":7}',  # 轮换原因不是字符串
    ],
)
def test_decode_record_treats_dirty_data_as_missing(raw: object) -> None:
    assert decode_record(raw) is None


def test_workdir_key_is_stable_and_path_insensitive() -> None:
    assert workdir_key("/tmp/agent-d51d9b8e-4a3b-4733-9f2c-000000000007") == workdir_key(Path("/tmp/agent-d51d9b8e-4a3b-4733-9f2c-000000000007/"))
    assert workdir_key("/tmp/agent-d51d9b8e-4a3b-4733-9f2c-000000000007") != workdir_key("/tmp/agent-d51d9b8e-4a3b-4733-9f2c-000000000008")


def test_line_key_only_parts_room_turns() -> None:
    """线路判据：有 room_id 才分线；DM / 交易 / 后台轮的空串 = 旧键不变。"""
    assert line_key(None) == ""
    assert line_key("") == ""
    assert line_key(12) == "room:12"
    assert line_key("12") == "room:12"


def test_session_keys_keep_default_line_byte_identical() -> None:
    """默认线（空串）三个键与改造前逐字相同：DM / 交易 / 竞争轮不受影响。"""
    assert session_key("claude") == "acp:claude"
    assert cli_session_key("claude") == "claude"
    assert cli_rebuild_key("claude") == "rk:claude"
    assert session_key("claude", "") == "acp:claude"


def test_session_keys_scope_room_line() -> None:
    """群聊线三条键都带 `room:{id}`，与 DM 键完全分开。"""
    line = line_key(12)
    assert session_key("claude", line) == "acp:claude:room:12"
    assert cli_session_key("claude", line) == "claude:room:12"
    assert cli_rebuild_key("claude", line) == "rk:claude:room:12"
    assert session_key("claude", line) != session_key("claude")
    assert session_key("claude", line_key(13)) != session_key("claude", line)


def test_reuse_defaults_to_long_lived_session() -> None:
    """对齐 CLI：默认开、默认不设空闲窗口（隔多久都复用）。"""
    assert reuse_enabled({}) is True
    assert reuse_enabled({"ARENA_ACP_REUSE": "0"}) is False
    assert reuse_enabled({"ARENA_ACP_REUSE": "off"}) is False
    assert reuse_minutes({}) == 0
    assert reuse_minutes({"ARENA_ACP_REUSE_MINUTES": "abc"}) == 0
    assert reuse_minutes({"ARENA_ACP_REUSE_MINUTES": "-5"}) == 0
    assert reuse_minutes({"ARENA_ACP_REUSE_MINUTES": "45"}) == 45


def test_reuse_verdict_rejects_only_real_blockers() -> None:
    now = 1_800_000_000.0
    workdir = workdir_key("/tmp/agent-d51d9b8e-4a3b-4733-9f2c-000000000007")
    fresh = _record(workdir=workdir, ended_at=now - 6 * 3600)

    # 六小时前结束、没配窗口：仍然复用（CLI 的长期续用语义）
    assert reuse_verdict(fresh, workdir=workdir, now=now, minutes=0) == ""
    # 显式配了窗口才过期
    assert "上限 30" in reuse_verdict(fresh, workdir=workdir, now=now, minutes=30)
    # 关掉开关 / 换目录 / 上轮异常 / 时间异常 / 没记录
    assert "ARENA_ACP_REUSE=0" in reuse_verdict(
        fresh, workdir=workdir, now=now, minutes=0, enabled=False
    )
    assert reuse_verdict(fresh, workdir="other", now=now, minutes=0) == "工作目录已变"
    assert "error" in reuse_verdict(
        _record(workdir=workdir, ended_at=now, stop_reason="error"),
        workdir=workdir,
        now=now,
        minutes=0,
    )
    assert "时间异常" in reuse_verdict(
        _record(workdir=workdir, ended_at=now + 3600),
        workdir=workdir,
        now=now,
        minutes=0,
    )
    assert reuse_verdict(None, workdir=workdir, now=now, minutes=0) == "没有上一轮会话记录"


def _at(year: int, month: int, day: int, hour: int, minute: int) -> float:
    """北京墙钟 → epoch 秒（跨天判据用真实时区算，不手搓偏移）。"""
    return datetime(year, month, day, hour, minute, tzinfo=CN_TZ).timestamp()


def test_reuse_verdict_keeps_session_within_same_natural_day() -> None:
    """同一天内跨分钟、跨小时都还复用：默认不设空闲窗口（CLI 长期续用语义）。"""
    workdir = workdir_key("/tmp/agent-d51d9b8e-4a3b-4733-9f2c-000000000007")
    ended = _at(2027, 1, 15, 9, 40)

    # 跨 5 分钟 / 跨 5 小时，都在同一天
    assert reuse_verdict(_record(workdir=workdir, ended_at=ended), workdir=workdir, now=_at(2027, 1, 15, 9, 45), minutes=0) == ""
    assert reuse_verdict(_record(workdir=workdir, ended_at=ended), workdir=workdir, now=_at(2027, 1, 15, 14, 30), minutes=0) == ""


def test_reuse_verdict_rolls_over_across_natural_day_only_in_daily_mode() -> None:
    """只有显式 daily 策略才按北京自然日重建；默认 continuous 跨日继续复用。"""
    workdir = workdir_key("/tmp/agent-d51d9b8e-4a3b-4733-9f2c-000000000007")
    ended = _at(2027, 1, 15, 23, 59)
    daily = SessionPolicy(mode="daily")

    verdict = reuse_verdict(
        _record(workdir=workdir, ended_at=ended),
        workdir=workdir,
        now=_at(2027, 1, 16, 0, 1),
        minutes=0,
        policy=daily,
    )
    assert "北京自然日" in verdict
    # 隔好几天同样按跨北京日处理
    assert "北京自然日" in reuse_verdict(
        _record(workdir=workdir, ended_at=ended),
        workdir=workdir,
        now=_at(2027, 1, 20, 9, 30),
        minutes=0,
        policy=daily,
    )
    # 默认 continuous：跨日不重建（由跨日刷新段更新事实）
    assert reuse_verdict(
        _record(workdir=workdir, ended_at=ended),
        workdir=workdir,
        now=_at(2027, 1, 16, 0, 1),
        minutes=0,
    ) == ""


def test_daily_policy_cross_day_uses_beijing_date_not_utc() -> None:
    """23:59 北京 = 15:59 UTC，次日 00:30 北京 = 16:30 UTC 同一天：UTC 同日但北京跨日。"""
    workdir = workdir_key("/tmp/agent-d51d9b8e-4a3b-4733-9f2c-000000000007")
    ended = _at(2027, 1, 15, 23, 59)
    now = _at(2027, 1, 16, 0, 30)

    assert (
        datetime.fromtimestamp(ended, tz=UTC).date()
        == datetime.fromtimestamp(now, tz=UTC).date()
    )  # UTC 同日，北京跨日
    assert "北京自然日" in reuse_verdict(
        _record(workdir=workdir, ended_at=ended),
        workdir=workdir,
        now=now,
        minutes=0,
        policy=SessionPolicy(mode="daily"),
    )


def test_reuse_verdict_dirty_time_does_not_trigger_cross_day() -> None:
    """时间脏（nan/inf）时跳过跨天判据：宁可继续用旧会话，也不因坏记录切掉。"""
    workdir = workdir_key("/tmp/agent-d51d9b8e-4a3b-4733-9f2c-000000000007")
    now = _at(2027, 1, 15, 10, 0)

    assert reuse_verdict(
        _record(workdir=workdir, ended_at=float("nan")), workdir=workdir, now=now, minutes=0
    ) == ""
    # inf 会被既有判据当成「未来时间」→ 时间异常，但绝不能落到跨天判据
    inf_verdict = reuse_verdict(
        _record(workdir=workdir, ended_at=float("inf")), workdir=workdir, now=now, minutes=0
    )
    assert "时间异常" in inf_verdict and "跨自然日" not in inf_verdict
    # 未来时间仍走既有的「时间异常」判据，不被跨天覆盖
    assert "时间异常" in reuse_verdict(
        _record(workdir=workdir, ended_at=now + 3600), workdir=workdir, now=now, minutes=0
    )


# --- adapter 侧：session/load 命中、回放抑制、失败降级 -------------------------

_ADAPTER = string.Template(
    """
import json
import sys
from pathlib import Path

METHODS = Path(${methods})
CAP = ${cap}
LOAD = ${load}
INIT = ${init}
NEW = ${new}

sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()


def note(method, params):
    with METHODS.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"method": method, "params": params}, ensure_ascii=False) + "\\n")


def update(text):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {
        "sessionId": "sess-new",
        "update": {"sessionUpdate": "agent_message_chunk",
                   "content": {"type": "text", "text": text}},
    }})


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}
    if mid is None:
        continue
    note(method, params)
    if method == "initialize":
        if INIT == "silent":
            continue
        if INIT == "error":
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32000, "message": "initialize failed"}})
            continue
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"loadSession": CAP, "mcpCapabilities": {"http": True}},
        }})
    elif method == "session/load":
        if LOAD == "silent":
            continue
        if LOAD == "error":
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32002, "message": "session not found"}})
        else:
            update("旧历史")
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "session/new":
        if NEW == "silent":
            continue
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-new"}})
    elif method == "session/prompt":
        update("新内容")
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
    else:
        send({"jsonrpc": "2.0", "id": mid,
              "error": {"code": -32601, "message": "unsupported"}})
"""
)


def _adapter(
    tmp_path: Path,
    *,
    cap: bool,
    load: str = "ok",
    init: str = "ok",
    new: str = "ok",
) -> Path:
    methods = tmp_path / "methods.jsonl"
    script = tmp_path / "adapter.py"
    script.write_text(
        _ADAPTER.substitute(
            methods=repr(str(methods)),
            cap=cap,
            load=repr(load),
            init=repr(init),
            new=repr(new),
        ),
        encoding="utf-8",
    )
    return script


def _callbacks(bucket: dict[str, list[str]]) -> dict[str, Any]:
    async def on_text(text: str) -> None:
        bucket.setdefault("text", []).append(text)

    async def on_thinking(text: str) -> None:
        bucket.setdefault("thinking", []).append(text)

    async def on_tool_call(payload: dict) -> None:
        pass

    async def on_tool_result(payload: dict) -> None:
        pass

    async def on_usage_event(payload: dict) -> None:
        pass

    async def on_progress(text: str) -> None:
        bucket.setdefault("progress", []).append(text)

    async def on_usage(usage: object) -> None:
        pass

    return {
        "on_text": on_text,
        "on_thinking": on_thinking,
        "on_tool_call": on_tool_call,
        "on_tool_result": on_tool_result,
        "on_usage_event": on_usage_event,
        "on_progress": on_progress,
        "on_usage": on_usage,
    }


def _methods(tmp_path: Path) -> list[dict[str, Any]]:
    path = tmp_path / "methods.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def _run(
    tmp_path: Path,
    script: Path,
    *,
    resume_session_id: str = "",
    resume_prompt: str = "",
    timeout: float = 30,
    cli: str = "claude",
) -> tuple[RunResult, dict[str, list[str]]]:
    bucket: dict[str, list[str]] = {}
    result = await run_acp_streaming(
        cli=cli,
        command=(sys.executable, str(script)),
        prompt="FULL-PROMPT 四段上下文",
        resume_session_id=resume_session_id,
        resume_prompt=resume_prompt,
        resume_prompt_dynamic=resume_prompt,
        cwd=tmp_path,
        session_id="wake:1",
        mcp_servers=arena_mcp_servers("http://127.0.0.1:8700", session_id="wake:1"),
        env=dict(os.environ),
        timeout=timeout,
        # 会话复用/超时用例不测工具闸：默认 allow_web=False 会触发受限档降级/拒绝，
        # 与本组用例的会话语义无关，这里显式无限制。
        allow_web=True,
        **_callbacks(bucket),
    )
    return result, bucket


async def test_transport_reuses_session_and_drops_history_replay(tmp_path: Path) -> None:
    script = _adapter(tmp_path, cap=True, load="ok")

    result, bucket = await _run(
        tmp_path,
        script,
        resume_session_id="sess-old",
        resume_prompt="RESUME-PROMPT 增量",
    )

    assert result.error_code == "" and result.stop_reason == "end_turn"
    assert result.session_reused is True
    assert result.session_id == "sess-old"
    # load 回放的「旧历史」必须被丢掉，只有本轮的新内容流出
    assert bucket["text"] == ["新内容"]
    assert any("已复用" in text for text in bucket["progress"])

    methods = _methods(tmp_path)
    assert [m["method"] for m in methods] == [
        "initialize",
        "session/load",
        "session/prompt",
    ]
    load = next(m for m in methods if m["method"] == "session/load")
    assert load["params"]["sessionId"] == "sess-old"
    assert load["params"]["cwd"] == str(tmp_path)
    # Claude 会话请求要带 SDK 隔离选项（item 562）：关 settings/插件 hooks + 只认 Arena MCP。
    assert load["params"]["_meta"] == {
        "claudeCode": {
            "options": {"settings": {"disableAllHooks": True}, "strictMcpConfig": True}
        }
    }
    prompt = next(m for m in methods if m["method"] == "session/prompt")
    assert prompt["params"]["prompt"][0]["text"] == "RESUME-PROMPT 增量"


def test_claude_acp_session_meta_only_for_claude() -> None:
    expected = {
        "claudeCode": {
            "options": {"settings": {"disableAllHooks": True}, "strictMcpConfig": True}
        }
    }
    assert claude_acp_session_meta("claude") == expected
    assert claude_acp_session_meta("dsh") == {}
    assert claude_acp_session_meta("codex") == {}
    first = claude_acp_session_meta("claude")
    second = claude_acp_session_meta("claude")
    assert first is not second and first["claudeCode"] is not second["claudeCode"]


async def test_transport_session_new_sends_isolation_meta_only_for_claude(
    tmp_path: Path,
) -> None:
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    claude_script = _adapter(claude_dir, cap=True)
    claude_result, _ = await _run(claude_dir, claude_script, cli="claude")
    assert claude_result.ok
    claude_new = next(m for m in _methods(claude_dir) if m["method"] == "session/new")
    assert claude_new["params"]["_meta"] == {
        "claudeCode": {
            "options": {"settings": {"disableAllHooks": True}, "strictMcpConfig": True}
        }
    }

    dsh_dir = tmp_path / "dsh"
    dsh_dir.mkdir()
    dsh_script = _adapter(dsh_dir, cap=True)
    dsh_result, _ = await _run(dsh_dir, dsh_script, cli="dsh")
    assert dsh_result.ok
    dsh_new = next(m for m in _methods(dsh_dir) if m["method"] == "session/new")
    assert "_meta" not in dsh_new["params"]


async def test_transport_load_rejection_fails_explicitly_without_new_session(
    tmp_path: Path,
) -> None:
    """显式恢复被 adapter 拒绝：本轮明确失败，不悄悄 `session/new`。"""
    script = _adapter(tmp_path, cap=True, load="error")

    result, bucket = await _run(
        tmp_path,
        script,
        resume_session_id="sess-old",
        resume_prompt="RESUME-PROMPT 增量",
    )

    assert result.error_code == "reuse_failed"
    assert result.session_reused is False
    assert result.session_id == ""
    assert result.load_failed is False
    assert bucket.get("text", []) == []
    assert "请显式开始新会话后再发消息" in result.stderr
    methods = [m["method"] for m in _methods(tmp_path)]
    assert methods == ["initialize", "session/load"]


async def test_transport_lacks_resume_capability_fails_explicitly(tmp_path: Path) -> None:
    """adapter 未声明恢复能力：显式 reuse_unsupported，不回退新会话。"""
    script = _adapter(tmp_path, cap=False)

    result, bucket = await _run(
        tmp_path, script, resume_session_id="sess-old", resume_prompt="增量"
    )

    assert result.error_code == "reuse_unsupported"
    assert result.session_reused is False
    assert result.session_id == ""
    assert bucket.get("text", []) == []
    assert "当前 ACP adapter 未声明会话恢复能力" in result.stderr
    assert [m["method"] for m in _methods(tmp_path)] == ["initialize"]


async def test_transport_initialize_timeout_reports_timeout_not_unbound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """initialize 不回包：收场是握手超时，不是 UnboundLocalError / 复用超时。

    旧实现把 `load_failed = False` 放在 `try` 里、`session/load` 之前；只要握手阶段
    （initialize 超时/RPC 错误/进程退出）先收场，函数末尾读 `load_failed` 就会抛
    UnboundLocalError，真实原因被盖掉。这里把**握手**预算调小确定性复现（用 5s 而不是
    卡到系统启动时间上：默认握手预算 60s，这里只求「比整轮 30s 先到点」）；
    `session/load` 预算保持默认，不参与。
    """
    caplog.set_level(logging.WARNING, logger="app.agent.listener.acp.transport")
    monkeypatch.setattr(transport_mod, "HANDSHAKE_TIMEOUT_SECONDS", 5.0)
    script = _adapter(tmp_path, cap=True, init="silent")

    result, bucket = await _run(
        tmp_path,
        script,
        resume_session_id="sess-old",
        resume_prompt="增量",
        timeout=30,
    )

    assert result.timed_out is True
    assert result.stop_reason == "timeout"
    assert result.error_code == ""
    assert result.session_reused is False
    assert result.load_failed is False
    assert result.session_id == ""
    assert not any("复用" in text for text in bucket.get("progress", []))
    # 阶段归因要说清是 initialize，而不是含糊的「握手」或复用失败
    assert "ACP 握手超时（initialize 未在 5.0s 内返回" in caplog.text


async def test_transport_session_new_timeout_names_its_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """session/new 不回包：同样按握手超时收场，日志必须写 session/new 而不是 initialize。"""
    caplog.set_level(logging.WARNING, logger="app.agent.listener.acp.transport")
    monkeypatch.setattr(transport_mod, "HANDSHAKE_TIMEOUT_SECONDS", 5.0)
    script = _adapter(tmp_path, cap=True, new="silent")

    result, _ = await _run(tmp_path, script, timeout=30)

    assert result.timed_out is True
    assert result.stop_reason == "timeout"
    assert result.error_code == ""
    assert result.session_reused is False
    assert result.load_failed is False
    assert "ACP 握手超时（session/new 未在 5.0s 内返回" in caplog.text
    # 走到 session/new、但没进 prompt
    assert [m["method"] for m in _methods(tmp_path)] == ["initialize", "session/new"]


async def test_transport_post_handshake_callback_timeout_is_not_labelled_handshake(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """握手已完成后回调抛 TimeoutError：收场仍是超时，但日志不能说成握手超时。

    旧日志在外层 `except TimeoutError` 里无条件写「握手超时（handshake_phase）」，
    而 `on_system_prompt` 这类回调在同一层被 await，超时会被误标成 initialize。
    """
    caplog.set_level(logging.WARNING, logger="app.agent.listener.acp.transport")
    script = _adapter(tmp_path, cap=True, load="ok")
    bucket: dict[str, list[str]] = {}
    callbacks = _callbacks(bucket)

    async def on_system_prompt(_state: object) -> None:
        raise TimeoutError("callback timed out")

    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="FULL-PROMPT 四段上下文",
        resume_session_id="sess-old",
        resume_prompt="RESUME-PROMPT 增量",
        resume_prompt_dynamic="RESUME-PROMPT 增量",
        cwd=tmp_path,
        session_id="wake:1",
        mcp_servers=arena_mcp_servers("http://127.0.0.1:8700", session_id="wake:1"),
        env=dict(os.environ),
        timeout=30,
        allow_web=True,
        on_system_prompt=on_system_prompt,
        **callbacks,
    )

    assert result.timed_out is True
    assert result.stop_reason == "timeout"
    # 会话已经建立（load 成功），但业务 prompt 还没发出去
    assert result.session_id == "sess-old"
    assert [m["method"] for m in _methods(tmp_path)] == ["initialize", "session/load"]
    assert "握手超时" not in caplog.text
    assert "ACP 非握手阶段超时" in caplog.text


async def test_transport_initialize_rejection_is_protocol_not_reuse(
    tmp_path: Path,
) -> None:
    """initialize 被拒：按原始 RPC 错误归为 protocol，不伪造复用失败。"""
    script = _adapter(tmp_path, cap=True, init="error")

    result, _ = await _run(
        tmp_path,
        script,
        resume_session_id="sess-old",
        resume_prompt="增量",
        timeout=30,
    )

    assert result.error_code == "protocol"
    assert result.timed_out is False
    assert result.session_reused is False
    assert result.load_failed is False
    assert result.session_id == ""
    # 握手没过就不该发 session/load / session/new / session/prompt
    assert [m["method"] for m in _methods(tmp_path)] == ["initialize"]


async def test_transport_load_timeout_marks_reuse_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 只压缩 session/load 的预算：握手必须留足进程启动时间，否则慢机器上先超时的是
    # initialize，用例会从「复用超时」变成「握手超时」而假红。
    monkeypatch.setattr(transport_mod, "SESSION_LOAD_TIMEOUT_SECONDS", 0.3)
    script = _adapter(tmp_path, cap=True, load="silent")

    started = time.monotonic()
    result, _ = await _run(
        tmp_path,
        script,
        resume_session_id="sess-old",
        resume_prompt="增量",
        timeout=5,
    )

    assert time.monotonic() - started < 4  # 不能让整轮等到 timeout 才收场
    assert result.error_code == "reuse_timeout"
    assert result.timed_out is False
    assert result.session_reused is False
    assert result.load_failed is False


# --- daemon 侧：落库 / 复用闸 / 超时重试 ---------------------------------------


class ReuseClient(FakeTurnClient):
    """按 `cli_sessions` 的 key 存会话号（CLI 裸键 / ACP `acp:<cli>` 键并存）。"""

    def __init__(self, sessions: dict[str, str] | None = None) -> None:
        super().__init__()
        self.sessions = dict(sessions or {})
        self.session_keys: list[str] = []
        self.room_replies: list[tuple[int, str, str | None]] = []

    async def memory_files(self, agent_id: str) -> list[dict[str, Any]] | None:
        """room 轮也会走记忆下发；返回 None = 沿用本地文件（这些用例不测记忆）。"""
        return None

    async def room_reply(
        self, room_id: int, content: str, *, batch_id: str | None = None
    ) -> dict[str, Any] | None:
        self.room_replies.append((room_id, content, batch_id))
        return {"id": 1}

    async def cli_session(self, cli: str) -> str:
        return self.sessions.get(cli, "")

    async def set_cli_session(
        self, cli: str, session_id: str, *, batch_id: str = ""
    ) -> None:
        self.session_batch_id = batch_id
        self.sessions[cli] = session_id
        self.session_writes.append(session_id)
        self.session_keys.append(cli)

    async def set_cli_session_cas(
        self,
        cli: str,
        session_id: str,
        *,
        expected: str,
        batch_id: str = "",
    ) -> bool:
        if self.sessions.get(cli, "") != expected:
            self.cas_conflicts += 1
            return False
        await self.set_cli_session(cli, session_id, batch_id=batch_id)
        return True


def _daemon(
    monkeypatch: pytest.MonkeyPatch,
    listener_mod,
    client: ReuseClient,
    workdir: Path,
    *,
    payload: dict[str, Any] | None = None,
):
    monkeypatch.setattr(
        listener_mod,
        "detect_adapter",
        lambda cli, configured="": {
            "available": True,
            "path": "/fake/claude-agent-acp",
            "kind": cli,
            "version": "",
            "reason": "找到 /fake/claude-agent-acp",
            "source": "PATH",
        },
    )
    listener = listener_mod.Listener(
        listener_mod.ListenerConfig(agent_id=AGENT_7, cli="claude", workdir=workdir, transport="acp")
    )
    listener.client = client

    async def fake_context(item):
        return (
            _ctx(event_payload=payload or {"batch_id": "turn-1"}),
            EventDelta(window=2, new=2, since_last_wake=True),
            _rebuild_key(),
        )

    monkeypatch.setattr(listener, "_context", fake_context)
    return listener


_ITEM = {
    "session_id": "wake:91",
    "run_id": 46,
    "agent_id": AGENT_7,
    "event_payload": {"batch_id": "turn-1"},
}

_ROOM_PAYLOAD = {
    "batch_id": "room12-c1-alpha",
    "room_id": 12,
    "room_name": "早盘",
    "members": ["阿戊", "小北"],
}
_ROOM_ITEM = {
    "session_id": "wake:room-91",
    "run_id": 47,
    "agent_id": AGENT_7,
    "event_payload": _ROOM_PAYLOAD,
}


def _fake_acp(calls: list[dict], results: list[RunResult]):
    async def fake(**kwargs):
        calls.append(kwargs)
        await kwargs["on_text"]("ok")
        return results.pop(0)

    return fake


def _result(
    *,
    session_id: str = "sess-new",
    reused: bool = False,
    tokens: int = 0,
    **over: Any,
) -> RunResult:
    base: dict[str, Any] = {
        "exit_code": 0,
        "stdout": "",
        "stderr": "",
        "duration_s": 0.1,
        "session_id": session_id,
        "stop_reason": "end_turn",
        "session_reused": reused,
        "token_usage": TokenUsage(input=tokens, measured=bool(tokens), source="acp"),
    }
    base.update(over)
    return RunResult(**base)


def _rebuild_key() -> str:
    """会话重建键（item 273 S1）：测试只关心「上一轮存的和本轮一致」。"""
    return "rk:turn-1"


def _seeded_client(tmp_path: Path, **over: Any) -> ReuseClient:
    record = _record(
        workdir=workdir_key(tmp_path / "agent-d51d9b8e-4a3b-4733-9f2c-000000000007"),
        ended_at=over.pop("ended_at", time.time()),
        # 上一轮存的重建键要和本轮一致，否则会被判成「配置需要重建会话」
        rebuild_key=over.pop("rebuild_key", _rebuild_key()),
        **over,
    )
    return ReuseClient({session_key("claude"): encode_record(record)})


def _done_payload(client: ReuseClient) -> dict[str, Any]:
    done = [e for _, e in client.batches if e["kind"] == "done"]
    assert done, client.batches
    return done[-1]["payload"]


async def test_daemon_reuses_previous_session_with_resume_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agent.listener import daemon as listener_mod

    client = _seeded_client(
        tmp_path,
        turns=2,
        context_tokens=100,
        total_tokens=1000,
    )
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(calls, [_result(reused=True, session_id="sess-old", tokens=12)]),
    )

    outcome = await listener._run_session(_ITEM)

    assert outcome is not None and outcome.outcome == "acted"
    assert len(calls) == 1
    assert calls[0]["resume_session_id"] == "sess-old"
    assert "## 你是谁" in calls[0]["prompt"]
    assert "## 你是谁" not in calls[0]["resume_prompt"]
    assert _done_payload(client)["timing"]["acp_session_reused"] is True

    stored = decode_record(client.sessions[session_key("claude")])
    assert stored is not None and stored.session_id == "sess-old"
    assert stored.stop_reason == "end_turn"
    # 轮数接上、上下文用量取最近一轮、累计吞吐按轮相加（含缓存输入）；
    # 没请求轮换时标记保持清空（请求轮换的路径见 test_acp_session_rotation.py）
    assert stored.turns == 3
    assert stored.context_tokens == 12
    assert stored.total_tokens == 1012
    assert stored.rotate_requested_at == 0.0
    assert stored.rotate_reason == ""


async def test_daemon_does_not_reuse_session_after_abnormal_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agent.listener import daemon as listener_mod

    client = _seeded_client(tmp_path, stop_reason="error")
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(listener_mod, "run_acp_streaming", _fake_acp(calls, [_result()]))

    outcome = await listener._run_session(_ITEM)

    assert outcome is not None and outcome.outcome == "acted"
    # 异常收尾的会话不复用：开头先把废记录清掉，再按新会话跑
    assert calls[0]["resume_session_id"] == ""
    # 不回用半截会话：旧记录被新会话覆盖，落库的是本轮新号
    stored = decode_record(client.sessions[session_key("claude")])
    assert stored is not None and stored.session_id == "sess-new"
    assert _done_payload(client)["timing"]["acp_session_reused"] is False


async def test_daemon_reuse_switch_off_keeps_record_but_skips_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agent.listener import daemon as listener_mod

    client = _seeded_client(tmp_path)
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(listener_mod, "run_acp_streaming", _fake_acp(calls, [_result()]))
    monkeypatch.setenv("ARENA_ACP_REUSE", "0")

    outcome = await listener._run_session(_ITEM)

    assert outcome is not None and outcome.outcome == "acted"
    assert calls[0]["resume_session_id"] == ""
    # 关开关只是不接，不在开头销毁旧记录（与 /new / 异常收尾的清除语义分开）
    assert "" not in client.session_writes
    assert client.session_writes[0] != ""


async def test_daemon_dirty_record_fails_explicitly_and_keeps_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """损坏记录不能假装没有：显式恢复失败、保留原记录、不悄悄新建。"""
    from app.agent.listener import daemon as listener_mod

    client = ReuseClient({session_key("claude"): "{not-json"})
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(
            calls,
            [
                _result(
                    exit_code=1,
                    session_id="",
                    error_code="reuse_failed",
                    stderr="上一轮会话记录损坏；本轮未启动新会话，请显式开始新会话（/new）后再发消息",
                )
            ],
        ),
    )

    outcome = await listener._run_session(_ITEM)

    assert outcome is not None and outcome.outcome == "blocked"
    assert len(calls) == 1
    assert calls[0]["resume_session_id"] == ""
    assert "记录损坏" in calls[0]["resume_error"]
    assert client.session_writes == []
    assert client.sessions[session_key("claude")] == "{not-json"
    errors = [e["payload"] for _, e in client.batches if e["kind"] == "error"]
    assert errors and errors[-1]["code"] == "reuse_failed"
    assert "显式开始新会话" in errors[-1]["message"]


async def test_daemon_reuse_timeout_fails_without_retry_or_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from app.agent.listener import daemon as listener_mod

    caplog.set_level(logging.INFO, logger="app.agent.listener.daemon")
    client = _seeded_client(tmp_path)
    before = client.sessions[session_key("claude")]
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(
            calls,
            [
                _result(
                    exit_code=1,
                    session_id="",
                    error_code="reuse_timeout",
                    stderr="session/load 超时；本轮未启动新会话，请显式开始新会话后再发消息",
                )
            ],
        ),
    )

    outcome = await listener._run_session(_ITEM)

    assert outcome is not None and outcome.outcome == "blocked"
    assert len(calls) == 1
    assert calls[0]["resume_session_id"] == "sess-old"
    assert client.session_writes == []
    assert client.sessions[session_key("claude")] == before
    assert not any(
        "已新开本轮会话" in str(e.get("payload", {}).get("message", ""))
        for _, e in client.batches
    )
    errors = [e["payload"] for _, e in client.batches if e["kind"] == "error"]
    assert errors and errors[-1]["code"] == "reuse_timeout"
    # 旧记录保留着，轮末日志不能谎称「已新开」。
    assert "复用失败，保留旧记录" in caplog.text
    assert "复用失败，已新开" not in caplog.text


async def test_daemon_model_reset_failure_keeps_adapter_stderr_out_of_warning_and_bubble(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """item 561 + 562：重置失败 warning、下一轮失败气泡只放结构化错误，DSH stderr 噪声另存。"""
    from app.agent.listener import daemon as listener_mod

    client = _seeded_client(tmp_path)
    record = decode_record(client.sessions[session_key("claude")])
    assert record is not None
    client.sessions[model_state_key("claude")] = encode_model_state(
        record.session_id,
        override_applied=True,
        defaults={"model": '["deepseek-official","deepseek-v4-flash"]'},
    )
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict[str, Any]] = []
    structured = "config option 'model' 的值不在 adapter 广告的选项内"
    noise = (
        "[llm-deepseek-account] model listing from https://api.deepseek.com/models "
        "loaded 2 model(s), skipped 0 row(s)\n"
        "[llm-deepseek-api-key] model listing from https://api.deepseek.com/models "
        "loaded 2 model(s), skipped 0 row(s)"
    )

    async def fake_acp(**kwargs: Any) -> RunResult:
        calls.append(kwargs)
        if len(calls) == 1:
            return _result(
                exit_code=1,
                session_id="",
                error_code=MODEL_RESET_FAILED_CODE,
                stderr=structured,
                debug_stderr=noise,
                prompt_started=False,
            )
        return _result(
            exit_code=1,
            session_id="",
            error_code="protocol",
            stderr=structured,
            debug_stderr=noise,
            prompt_started=False,
        )

    monkeypatch.setattr(listener_mod, "run_acp_streaming", fake_acp)
    caplog.set_level(logging.WARNING, logger="app.agent.listener.daemon")

    outcome = await listener._run_session(_ITEM)

    assert outcome is not None and outcome.outcome == "blocked"
    assert len(calls) == 2
    assert calls[0]["resume_session_id"] == "sess-old"
    assert calls[0]["config_reset"] is True
    assert calls[1]["resume_session_id"] == ""
    assert "本地默认模型重置未生效" in caplog.text
    assert structured in caplog.text
    assert "[llm-deepseek-account]" not in caplog.text
    assert "[llm-deepseek-api-key]" not in caplog.text
    errors = [e["payload"] for _, e in client.batches if e["kind"] == "error"]
    assert errors and structured in errors[-1]["message"]
    assert "[llm-deepseek-account]" not in errors[-1]["message"]
    assert "[llm-deepseek-api-key]" not in errors[-1]["message"]
    run_dir = (
        listener.config.agent_dir
        / "runs"
        / str(_ITEM["session_id"]).replace(":", "-")
    )
    assert (run_dir / "stderr.retry1.log").read_text(encoding="utf-8") == structured
    saved = (run_dir / "adapter.stderr.retry1.log").read_text(encoding="utf-8")
    assert "[llm-deepseek-account]" in saved and "[llm-deepseek-api-key]" in saved


# --- 独立 room session（断点 9）：room 轮走自己的会话线，不碰 DM ------------------


async def test_daemon_room_turn_reuses_only_its_room_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """room 轮从 `acp:<cli>:room:{id}` 取/写会话；DM 的 `acp:<cli>` 记录逐字节不变。"""
    from app.agent.listener import daemon as listener_mod

    dm_record = _record(
        session_id="sess-dm",
        rebuild_key=_rebuild_key(),
        turns=4,
        workdir=workdir_key(tmp_path / "agent-d51d9b8e-4a3b-4733-9f2c-000000000007"),
    )
    room_record = _record(
        session_id="sess-room",
        rebuild_key=_rebuild_key(),
        turns=2,
        workdir=workdir_key(tmp_path / "agent-d51d9b8e-4a3b-4733-9f2c-000000000007"),
    )
    dm_raw = encode_record(dm_record)
    client = ReuseClient(
        {
            session_key("claude"): dm_raw,
            session_key("claude", line_key(12)): encode_record(room_record),
        }
    )
    listener = _daemon(
        monkeypatch,
        listener_mod,
        client,
        tmp_path,
        payload=_ROOM_PAYLOAD,
    )
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(calls, [_result(reused=True, session_id="sess-room", tokens=7)]),
    )

    outcome = await listener._run_session(_ROOM_ITEM)

    assert outcome is not None and outcome.outcome == "acted"
    # 复用 room 自己的会话，而不是 DM 的 sess-dm
    assert calls[0]["resume_session_id"] == "sess-room"
    assert _done_payload(client)["timing"]["acp_session_reused"] is True
    # DM 记录一个字节都没动，也没被写回
    assert client.sessions[session_key("claude")] == dm_raw
    assert session_key("claude") not in client.session_keys
    # room 线的轮数接上，仍写在自己的键上
    stored = decode_record(client.sessions[session_key("claude", line_key(12))])
    assert stored is not None and stored.session_id == "sess-room"
    assert stored.turns == 3


async def test_daemon_dm_turn_never_touches_room_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DM / 交易轮仍只读写 `acp:<cli>`：room 线的记录既不被读，也不被清。"""
    from app.agent.listener import daemon as listener_mod

    room_record = _record(session_id="sess-room", rebuild_key=_rebuild_key(), turns=2)
    room_raw = encode_record(room_record)
    client = ReuseClient({session_key("claude", line_key(12)): room_raw})
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(calls, [_result(session_id="sess-dm-new")]),
    )

    outcome = await listener._run_session(_ITEM)

    assert outcome is not None and outcome.outcome == "acted"
    # 默认线没有记录 → 新开会话；不会顺手借用 room 的会话
    assert calls[0]["resume_session_id"] == ""
    assert session_key("claude", line_key(12)) not in client.session_keys
    assert client.sessions[session_key("claude", line_key(12))] == room_raw
    stored = decode_record(client.sessions[session_key("claude")])
    assert stored is not None and stored.session_id == "sess-dm-new"


async def test_daemon_room_turn_scopes_cli_session_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI 降级路径同样分线：裸会话号与 `rk:` 指纹都写在 room 键上，DM 的 `claude`/`rk:claude` 不动。"""
    from app.agent.listener import daemon as listener_mod
    from app.agent.listener.runner import RunResult

    client = ReuseClient(
        {
            cli_session_key("claude"): "sid-dm",
            cli_rebuild_key("claude"): _rebuild_key(),
            cli_session_key("claude", line_key(12)): "sid-room",
            cli_rebuild_key("claude", line_key(12)): _rebuild_key(),
        }
    )
    listener = listener_mod.Listener(
        listener_mod.ListenerConfig(
            agent_id=AGENT_7, cli="claude", workdir=tmp_path, transport="cli"
        )
    )
    listener.client = client

    async def fake_context(item):
        return (
            _ctx(event_payload=_ROOM_PAYLOAD),
            EventDelta(window=2, new=2, since_last_wake=True),
            _rebuild_key(),
        )

    monkeypatch.setattr(listener, "_context", fake_context)
    seen: dict[str, Any] = {}

    async def fake_run(preset, prompt, **kwargs):
        seen["command"] = kwargs.get("command")
        return RunResult(
            exit_code=0,
            stdout="ok",
            stderr="",
            duration_s=0.1,
            session_id="sid-room-next",
        )

    monkeypatch.setattr(listener_mod, "run_cli_streaming", fake_run)

    outcome = await listener._run_session(_ROOM_ITEM)

    assert outcome is not None and outcome.outcome == "acted"
    command = seen["command"]
    assert command is not None
    assert command[command.index("--resume") + 1] == "sid-room"
    # room 线的裸会话号推进，DM 的与会话指纹都不动
    assert client.sessions[cli_session_key("claude", line_key(12))] == "sid-room-next"
    assert client.sessions[cli_session_key("claude")] == "sid-dm"
    assert client.sessions[cli_rebuild_key("claude")] == _rebuild_key()
    assert cli_rebuild_key("claude") not in client.session_keys


async def test_daemon_quota_failure_preserves_acp_mapping_and_reports_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """provider quota/通用失败不清 ACP 会话映射，done 记 failed + prompt_submitted。"""
    from app.agent.listener import daemon as listener_mod

    client = _seeded_client(tmp_path, turns=2, context_tokens=100, total_tokens=1000)
    key = session_key("claude")
    raw_before = client.sessions[key]
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(
            calls,
            [
                _result(
                    session_id="",
                    exit_code=1,
                    stderr="Insufficient Balance",
                    error_code="quota",
                    prompt_started=True,
                    token_usage=TokenUsage.unmeasured("acp"),
                )
            ],
        ),
    )

    outcome = await listener._run_session(_ITEM)

    assert outcome is not None and outcome.outcome == "blocked"
    assert client.done_failed is True
    assert client.done_failure_code == "quota"
    assert client.done_prompt_submitted is True
    assert client.session_writes == [], "quota 不是会话不可恢复，不能清 ACP 映射"
    assert client.sessions[key] == raw_before
    kinds = [e["kind"] for _, e in client.batches]
    assert "done" not in kinds and kinds[-1] == "error"
    payload = client.batches[-1][1]["payload"]
    assert payload["code"] == "quota" and payload["prompt_submitted"] is True
    assert payload["uncertain"] is True


async def test_daemon_session_gone_failure_clears_acp_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """provider 明确证明会话不存在/不可恢复才清映射，下一轮才可显式新开。"""
    from app.agent.listener import daemon as listener_mod

    client = _seeded_client(tmp_path, turns=2, context_tokens=100, total_tokens=1000)
    key = session_key("claude")
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(
            calls,
            [
                _result(
                    session_id="",
                    exit_code=1,
                    stderr="session not found: sess-old",
                    error_code="session_gone",
                    prompt_started=True,
                    token_usage=TokenUsage.unmeasured("acp"),
                )
            ],
        ),
    )

    outcome = await listener._run_session(_ITEM)

    assert outcome is not None and outcome.outcome == "blocked"
    assert client.done_failed is True
    assert client.done_failure_code == "session_gone"
    assert client.session_writes == [""]
    assert client.sessions[key] == ""


# --- 模型旁路状态（本地默认 + 覆盖标记；ACP 无 unset）-------------------------


def test_model_state_key_is_partitioned_by_line() -> None:
    assert model_state_key("dsh") == "am:dsh"
    room = line_key(12)
    assert model_state_key("dsh", room) == "am:dsh:room:12"
    assert model_state_key("dsh", line_key(12)) != model_state_key("dsh", line_key(13))
    assert model_state_key("dsh", line_key(12)) != model_state_key("claude", line_key(12))


def test_model_state_roundtrip_and_200_char_limit() -> None:
    enc = encode_model_state(
        "sess-abc",
        defaults={"model": '["p","m"]', "reasoning_effort": "high"},
        override_applied=True,
    )
    assert len(enc) <= MODEL_STATE_MAX_CHARS
    state = decode_model_state(enc)
    assert state is not None
    assert state.session_digest == session_digest("sess-abc")
    assert state.override_applied is True
    assert state.default_value("model") == '["p","m"]'
    assert state.default_value("reasoning_effort") == "high"
    assert state.default_value("missing") is None

    clean = encode_model_state("sess-abc", defaults={"model": '["p","m"]'})
    assert '"o"' not in clean
    clean_state = decode_model_state(clean)
    assert clean_state is not None and clean_state.override_applied is False

    # 没有会话号无法绑定：空串（调用方按未知处理）。
    assert encode_model_state("") == ""
    # 超 200 字符先丢 defaults 保留会话摘要/覆盖标记，保证仍能判定需要换会话。
    oversized = encode_model_state(
        "sess-abc",
        defaults={f"k{i}": "x" * 120 for i in range(4)},
        override_applied=True,
    )
    assert len(oversized) <= MODEL_STATE_MAX_CHARS
    dropped = decode_model_state(oversized)
    assert dropped is not None and dropped.override_applied is True
    assert dropped.defaults == ()
    # 没有 defaults 时摘要是定长 8 位，记录本身始终在 200 字符内。
    tiny = encode_model_state("x" * 500, override_applied=True)
    assert tiny and len(tiny) <= MODEL_STATE_MAX_CHARS

    for bad in (
        None,
        123,
        "",
        "not-json",
        "[]",
        "{" + '"s":"short"}',
        json.dumps({"s": "z" * 8}),
        json.dumps({"s": session_digest("sess-abc"), "o": True}),
        json.dumps({"s": session_digest("sess-abc"), "o": 2}),
        json.dumps({"s": session_digest("sess-abc"), "d": {"model": 1}}),
        json.dumps({"s": session_digest("sess-abc"), "d": {"model": "x" * 121}}),
        "x" * (MODEL_STATE_MAX_CHARS + 1),
    ):
        assert decode_model_state(bad) is None, bad


def test_evaluate_model_state_follow_local_matrix() -> None:
    sid = "sess-local"
    default_model = '["deepseek-official","deepseek-v4-flash"]'
    clean = encode_model_state(sid, defaults={"model": default_model})
    polluted = encode_model_state(
        sid, defaults={"model": default_model}, override_applied=True
    )
    polluted_no_default = encode_model_state(sid, override_applied=True)
    other_session = encode_model_state(
        "sess-other", defaults={"model": default_model}, override_applied=True
    )

    # 覆盖模式不动：由 daemon 按选中的覆盖值写 set_config_option。
    assert evaluate_model_state(
        sid, polluted, follow_local=False, model_supported=True, can_reset=True
    ) == ("", None)
    # 正常干净的 follow_local 会话：复用且不发 RPC。
    assert evaluate_model_state(
        sid, clean, follow_local=True, model_supported=True, can_reset=True
    ) == ("", None)
    # 已应用覆盖：有可信本地默认就显式重置回该默认。
    assert evaluate_model_state(
        sid, polluted, follow_local=True, model_supported=True, can_reset=True
    ) == ("", {"model": default_model})
    # 执行端不支持在线重置 → 换新会话。
    assert evaluate_model_state(
        sid, polluted, follow_local=True, model_supported=True, can_reset=False
    ) == (MODEL_STATE_REASON_NO_RESET, None)
    # 覆盖已应用但本地默认缺失 → 换新会话。
    assert evaluate_model_state(
        sid, polluted_no_default, follow_local=True, model_supported=True, can_reset=True
    ) == (MODEL_STATE_REASON_NO_DEFAULT, None)
    # 状态缺失/脏/绑定到了别的会话：adapter 支持 model 时按未知换新会话。
    for raw in (None, "", "dirty", other_session):
        assert evaluate_model_state(
            sid, raw, follow_local=True, model_supported=True, can_reset=True
        ) == (MODEL_STATE_REASON_UNKNOWN, None), raw
    # adapter 根本不广告 model：没有可被覆盖的模型，按旧语义复用。
    assert evaluate_model_state(
        sid, "", follow_local=True, model_supported=False, can_reset=True
    ) == ("", None)
    # 没有旧会话记录：本轮本来就是新会话。
    assert evaluate_model_state(
        "", "", follow_local=True, model_supported=True, can_reset=True
    ) == ("", None)
