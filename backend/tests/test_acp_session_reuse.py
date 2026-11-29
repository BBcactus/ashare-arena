"""ACP 跨轮会话复用：记录编码 / 复用闸 / `session/load` 与降级 / daemon 落库。

策略对齐 CLI 长期续用：默认一直复用（不设空闲窗口），只有开关关掉、workdir 变了、
上轮异常收尾、显式窗口过期才新开。复用失败一律降级新开，绝不让轮次失败。
"""

from __future__ import annotations

import json
import os
import string
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from app.agent.listener.acp import arena_mcp_servers
from app.agent.listener.acp import transport as transport_mod
from app.agent.listener.acp.session_reuse import (
    SessionRecord,
    decode_record,
    encode_record,
    reuse_enabled,
    reuse_minutes,
    reuse_verdict,
    session_key,
    workdir_key,
)
from app.agent.listener.acp.transport import run_acp_streaming
from app.agent.listener.prompt import EventDelta
from app.agent.listener.runner import RunResult
from app.agent.listener.usage import TokenUsage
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


# --- adapter 侧：session/load 命中、回放抑制、失败降级 -------------------------

_ADAPTER = string.Template(
    """
import json
import sys
from pathlib import Path

METHODS = Path(${methods})
CAP = ${cap}
LOAD = ${load}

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
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-new"}})
    elif method == "session/prompt":
        update("新内容")
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
    else:
        send({"jsonrpc": "2.0", "id": mid,
              "error": {"code": -32601, "message": "unsupported"}})
"""
)


def _adapter(tmp_path: Path, *, cap: bool, load: str = "ok") -> Path:
    methods = tmp_path / "methods.jsonl"
    script = tmp_path / "adapter.py"
    script.write_text(
        _ADAPTER.substitute(methods=repr(str(methods)), cap=cap, load=repr(load)),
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
) -> tuple[RunResult, dict[str, list[str]]]:
    bucket: dict[str, list[str]] = {}
    result = await run_acp_streaming(
        cli="claude",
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
    prompt = next(m for m in methods if m["method"] == "session/prompt")
    assert prompt["params"]["prompt"][0]["text"] == "RESUME-PROMPT 增量"


async def test_transport_falls_back_to_new_session_when_load_rejected(
    tmp_path: Path,
) -> None:
    script = _adapter(tmp_path, cap=True, load="error")

    result, bucket = await _run(
        tmp_path,
        script,
        resume_session_id="sess-old",
        resume_prompt="RESUME-PROMPT 增量",
    )

    assert result.error_code == "" and result.stop_reason == "end_turn"
    assert result.session_reused is False
    assert result.session_id == "sess-new"
    assert bucket["text"] == ["新内容"]
    assert "上一轮会话不可用，已新开本轮会话" in bucket["progress"]

    methods = [m["method"] for m in _methods(tmp_path)]
    assert methods[:3] == ["initialize", "session/load", "session/new"]
    prompt = next(m for m in _methods(tmp_path) if m["method"] == "session/prompt")
    # 降级新开时不能用增量 prompt（新会话里没有四段上下文）
    assert prompt["params"]["prompt"][0]["text"] == "FULL-PROMPT 四段上下文"


async def test_transport_skips_load_when_adapter_lacks_capability(tmp_path: Path) -> None:
    script = _adapter(tmp_path, cap=False)

    result, bucket = await _run(
        tmp_path, script, resume_session_id="sess-old", resume_prompt="增量"
    )

    assert result.error_code == "" and result.session_reused is False
    assert "session/load" not in [m["method"] for m in _methods(tmp_path)]
    assert "adapter 不支持会话复用，已新开本轮会话" in bucket["progress"]


async def test_transport_load_timeout_marks_reuse_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport_mod, "HANDSHAKE_TIMEOUT_SECONDS", 0.3)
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


# --- daemon 侧：落库 / 复用闸 / 超时重试 ---------------------------------------


class ReuseClient(FakeTurnClient):
    """按 `cli_sessions` 的 key 存会话号（CLI 裸键 / ACP `acp:<cli>` 键并存）。"""

    def __init__(self, sessions: dict[str, str] | None = None) -> None:
        super().__init__()
        self.sessions = dict(sessions or {})
        self.session_keys: list[str] = []

    async def cli_session(self, cli: str) -> str:
        return self.sessions.get(cli, "")

    async def set_cli_session(
        self, cli: str, session_id: str, *, batch_id: str = ""
    ) -> None:
        self.session_batch_id = batch_id
        self.sessions[cli] = session_id
        self.session_writes.append(session_id)
        self.session_keys.append(cli)


def _daemon(
    monkeypatch: pytest.MonkeyPatch,
    listener_mod,
    client: ReuseClient,
    workdir: Path,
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
            _ctx(event_payload={"batch_id": "turn-1"}),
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
    assert client.session_writes[0] == ""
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


async def test_daemon_dirty_record_falls_back_to_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agent.listener import daemon as listener_mod

    client = ReuseClient({session_key("claude"): "{not-json"})
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(listener_mod, "run_acp_streaming", _fake_acp(calls, [_result()]))

    outcome = await listener._run_session(_ITEM)

    assert outcome is not None and outcome.outcome == "acted"
    assert calls[0]["resume_session_id"] == ""
    assert "## 你是谁" in calls[0]["prompt"]
    # 脏数据在开头就被清掉，不是拿来试 load
    assert client.session_writes[0] == ""
    stored = decode_record(client.sessions[session_key("claude")])
    assert stored is not None and stored.session_id == "sess-new"


async def test_daemon_retries_with_new_session_after_reuse_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agent.listener import daemon as listener_mod

    client = _seeded_client(tmp_path)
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
                    stderr="session/load 超时",
                ),
                _result(session_id="sess-new"),
            ],
        ),
    )

    outcome = await listener._run_session(_ITEM)

    assert outcome is not None and outcome.outcome == "acted"
    assert len(calls) == 2
    assert calls[0]["resume_session_id"] == "sess-old"
    assert calls[1]["resume_session_id"] == ""
    progress = [e["payload"]["message"] for _, e in client.batches if e["kind"] == "progress"]
    assert "上一轮会话不可用，已新开本轮会话" in progress
    stored = decode_record(client.sessions[session_key("claude")])
    assert stored is not None and stored.session_id == "sess-new"
