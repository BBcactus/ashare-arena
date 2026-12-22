"""DSH 官方 ACP 生命周期（0.3.0-rc.4）隔离 fake peer 合约测试。

只用 `tests/fake_dsh_acp_peer.py` 的 JSON-RPC 进程，不接真实模型/用户 profile/数据库。
覆盖同 Arena 对话多轮：新建 → 跨进程 `session/list` 精确匹配 + `session/resume`；
cwd/profile 隔离拒绝；unsupported/not found/timeout/malformed 明确失败且绝不悄悄新建；
resume 期间回放旧更新丢弃；daemon 跨 Listener 重启保留记录；显式 `/new` 后才新开。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from app.agent.listener.acp import arena_mcp_servers
from app.agent.listener.acp.session_reuse import (
    decode_record,
    session_key,
)
from app.agent.listener.acp.transport import run_acp_streaming
from app.agent.listener.prompt import EventDelta
from app.agent.listener.runner import RunResult
from tests.listener_uuid_fixtures import AGENT_7
from tests.test_acp_session_reuse import ReuseClient
from tests.test_listener import _ctx

SCRIPT = Path(__file__).with_name("fake_dsh_acp_peer.py")


def _methods(store: Path) -> list[dict[str, Any]]:
    path = store / "methods.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _names(store: Path) -> list[str]:
    return [str(item["method"]) for item in _methods(store)]


def _behavior(store: Path, **behavior: Any) -> None:
    store.mkdir(parents=True, exist_ok=True)
    (store / "behavior.json").write_text(json.dumps(behavior), encoding="utf-8")


def _callbacks(bucket: dict[str, list[str]]) -> dict[str, Any]:
    async def on_text(text: str) -> None:
        bucket.setdefault("text", []).append(text)

    async def on_thinking(text: str) -> None:
        pass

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


async def _stream(
    store: Path,
    *,
    cwd: Path,
    prompt: str = "第一轮全量",
    resume_id: str = "",
    resume_prompt: str = "第二轮增量",
    resume_error: str = "",
    timeout: float = 8,
) -> tuple[RunResult, dict[str, list[str]], list[Any]]:
    bucket: dict[str, list[str]] = {}
    states: list[Any] = []

    async def on_system_prompt(state: Any) -> None:
        states.append(state)

    result = await run_acp_streaming(
        cli="dsh",
        command=(sys.executable, str(SCRIPT), str(store)),
        prompt=prompt,
        prompt_dynamic=prompt,
        resume_session_id=resume_id,
        resume_error=resume_error,
        resume_prompt=resume_prompt,
        resume_prompt_dynamic=resume_prompt,
        cwd=cwd,
        session_id="wake:1",
        mcp_servers=arena_mcp_servers("http://127.0.0.1:8700", session_id="wake:1"),
        env=dict(os.environ),
        timeout=timeout,
        on_system_prompt=on_system_prompt,
        **_callbacks(bucket),
    )
    return result, bucket, states


def _prompt_text(store: Path) -> str:
    prompts = [m for m in _methods(store) if m["method"] == "session/prompt"]
    assert len(prompts) >= 1
    blocks = prompts[-1]["params"]["prompt"]
    return "".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")


async def _seed(store: Path, cwd: Path, prompt: str = "第一轮全量") -> str:
    result, _, _ = await _stream(store, cwd=cwd, prompt=prompt)
    assert result.error_code == ""
    assert result.session_id
    return result.session_id


async def test_dsh_new_then_resume_exact_session_across_processes(tmp_path: Path) -> None:
    cwd = tmp_path / "arena-agent"
    cwd.mkdir()
    store = tmp_path / "dsh-store"

    first, first_bucket, first_states = await _stream(store, cwd=cwd, prompt="第一轮全量")
    sid = first.session_id
    assert first.error_code == "" and first.stop_reason == "end_turn"
    assert sid and first.session_reused is False
    assert first_bucket["text"] == ["新内容:第一轮全量"]
    assert _names(store) == ["initialize", "session/new", "session/prompt", "session/close"]
    assert first_states[0].session_reused is False
    assert first_states[0].resume_supported is True
    assert first_states[0].resume_method == "session/resume"

    second, second_bucket, second_states = await _stream(
        store,
        cwd=cwd,
        resume_id=sid,
        resume_prompt="第二轮增量",
    )
    assert second.error_code == "" and second.stop_reason == "end_turn"
    assert second.session_id == sid and second.session_reused is True
    assert second_bucket["text"] == ["新内容:第二轮增量"]
    assert any("已复用上一轮会话" in text for text in second_bucket["progress"])
    assert [m["method"] for m in _methods(store)] == [
        "initialize",
        "session/new",
        "session/prompt",
        "session/close",
        "initialize",
        "session/list",
        "session/resume",
        "session/prompt",
        "session/close",
    ]
    methods = _methods(store)
    assert methods[5]["params"]["cwd"] == str(cwd)
    resume = next(m for m in methods if m["method"] == "session/resume")
    assert resume["params"]["sessionId"] == sid
    assert resume["params"]["cwd"] == str(cwd)
    assert _prompt_text(store) == "第二轮增量"
    assert second_states[0].context_session_id == sid
    assert second_states[0].session_reused is True
    assert second_states[0].resume_supported is True
    assert second_states[0].resume_method == "session/resume"


async def test_dsh_list_paginates_and_matches_exact_session(tmp_path: Path) -> None:
    cwd = tmp_path / "arena-agent"
    cwd.mkdir()
    store = tmp_path / "dsh-store"
    first = await _seed(store, cwd, prompt="更早的会话")
    _behavior(store, page_size=1)
    second = await _seed(store, cwd, prompt="较新的会话")
    assert first != second

    result, bucket, _ = await _stream(store, cwd=cwd, resume_id=first, resume_prompt="回收旧会话")
    assert result.error_code == ""
    assert result.session_id == first and result.session_reused is True
    assert bucket["text"] == ["新内容:回收旧会话"]
    methods = _methods(store)
    listed = [m for m in methods if m["method"] == "session/list"]
    assert len(listed) == 2
    assert listed[0]["params"]["cwd"] == str(cwd)
    assert "cursor" not in listed[0]["params"]
    assert listed[1]["params"]["cursor"] == "cursor:1"
    resumed = [m for m in methods if m["method"] == "session/resume"]
    assert [m["params"]["sessionId"] for m in resumed] == [first]
    last_init = max(i for i, m in enumerate(methods) if m["method"] == "initialize")
    assert [m["method"] for m in methods[last_init:]] == [
        "initialize",
        "session/list",
        "session/list",
        "session/resume",
        "session/prompt",
        "session/close",
    ]


async def test_dsh_cwd_and_profile_store_isolation_rejects_without_new(tmp_path: Path) -> None:
    cwd_a = tmp_path / "dir-a"
    cwd_b = tmp_path / "dir-b"
    cwd_a.mkdir()
    cwd_b.mkdir()
    store_a = tmp_path / "profile-a"
    store_b = tmp_path / "profile-b"
    sid = await _seed(store_a, cwd_a, prompt="A 目录首轮")

    other_cwd, _, _ = await _stream(store_a, cwd=cwd_b, resume_id=sid)
    assert other_cwd.error_code == "reuse_not_found"
    assert other_cwd.session_id == ""
    assert "本轮未启动新会话" in other_cwd.stderr and "显式开始新会话" in other_cwd.stderr
    # 只有首轮那一次 session/new；错误请求不发送 session/resume / prompt / new
    assert _names(store_a)[-2:] == ["initialize", "session/list"]

    other_profile, _, _ = await _stream(store_b, cwd=cwd_a, resume_id=sid)
    assert other_profile.error_code == "reuse_not_found"
    assert other_profile.session_id == ""
    assert "本轮未启动新会话" in other_profile.stderr
    assert _names(store_a) == [
        "initialize",
        "session/new",
        "session/prompt",
        "session/close",
        "initialize",
        "session/list",
    ]
    assert _names(store_b) == ["initialize", "session/list"]


async def test_dsh_resume_unsupported_fails_explicitly_without_new(tmp_path: Path) -> None:
    cwd = tmp_path / "arena-agent"
    cwd.mkdir()
    store = tmp_path / "dsh-store"
    _behavior(store, capabilities={"list": {}})

    result, bucket, _ = await _stream(store, cwd=cwd, resume_id="sess-old")

    assert result.error_code == "reuse_unsupported"
    assert result.session_id == ""
    assert result.timed_out is False
    assert "未声明会话恢复能力" in result.stderr
    assert "显式开始新会话" in result.stderr
    assert bucket.get("text", []) == []
    assert _names(store) == ["initialize"]


async def test_dsh_resume_not_found_malformed_and_rpc_errors_fail_without_new(tmp_path: Path) -> None:
    cwd = tmp_path / "arena-agent"
    cwd.mkdir()
    store = tmp_path / "dsh-store"
    sid = await _seed(store, cwd)
    before = len(_names(store))

    not_found, _, _ = await _stream(store, cwd=cwd, resume_id="sess-missing")
    assert not_found.error_code == "reuse_not_found"
    assert not_found.session_id == ""
    assert "显式开始新会话" in not_found.stderr
    assert _names(store)[before:] == ["initialize", "session/list"]

    _behavior(store, list_mode="malformed")
    malformed, _, _ = await _stream(store, cwd=cwd, resume_id=sid)
    assert malformed.error_code == "reuse_failed"
    assert malformed.session_id == ""
    assert "session/list" in malformed.stderr and "显式开始新会话" in malformed.stderr
    assert _names(store)[before:] == [
        "initialize",
        "session/list",
        "initialize",
        "session/list",
    ]

    _behavior(store)
    rejected, _, _ = await _stream(store, cwd=cwd, resume_id=sid, resume_prompt="")
    assert rejected.error_code == ""
    assert rejected.session_reused is True
    assert rejected.session_id == sid


async def test_dsh_resume_rpc_error_fails_without_new(tmp_path: Path) -> None:
    cwd = tmp_path / "arena-agent"
    cwd.mkdir()
    store = tmp_path / "dsh-store"
    sid = await _seed(store, cwd)
    _behavior(store, resume_mode="error")

    result, bucket, _ = await _stream(store, cwd=cwd, resume_id=sid)

    assert result.error_code == "reuse_failed"
    assert result.session_id == ""
    assert "session/resume" in result.stderr and "显式开始新会话" in result.stderr
    assert bucket.get("text", []) == []
    assert _names(store)[-3:] == ["initialize", "session/list", "session/resume"]


@pytest.mark.parametrize("silent", ["list", "resume"])
async def test_dsh_list_or_resume_timeout_fails_without_new(
    tmp_path: Path, silent: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd = tmp_path / "arena-agent"
    cwd.mkdir()
    store = tmp_path / "dsh-store"
    sid = await _seed(store, cwd)
    _behavior(store, list_mode="silent" if silent == "list" else "ok",
              resume_mode="silent" if silent == "resume" else "ok")
    # 只压缩恢复阶段预算：整轮预算必须留足进程启动时间，否则慢机器上先超时的
    # 是 initialize（0.5s 整轮预算实测会被启动吃光），用例会从「复用超时」变成假红。
    monkeypatch.setattr(
        "app.agent.listener.acp.transport.SESSION_LOAD_TIMEOUT_SECONDS", 0.5
    )

    started = __import__("time").monotonic()
    result, bucket, _ = await _stream(store, cwd=cwd, resume_id=sid, timeout=30)
    elapsed = __import__("time").monotonic() - started

    assert result.error_code == "reuse_timeout"
    assert result.session_id == "" and result.timed_out is False
    assert "显式开始新会话" in result.stderr
    # 墙钟只作「没等满 30s 硬超时」的粗护栏：elapsed 含子进程启动 + 0.5s 恢复超时，
    # 机器/容器瞬时满载时实测可到 ~11s（第七轮批量跑）；放宽到 15s，不再卡 4s。
    assert elapsed < 15
    assert bucket.get("text", []) == []
    names = _names(store)
    assert names[-1] == ("session/list" if silent == "list" else "session/resume")
    assert "session/new" not in names[len(names) - (2 if silent == "list" else 3):]


async def test_dsh_resume_error_guard_and_replay_suppressed(tmp_path: Path) -> None:
    cwd = tmp_path / "arena-agent"
    cwd.mkdir()
    store = tmp_path / "dsh-store"
    sid = await _seed(store, cwd, prompt="上一轮旧内容")
    before = len(_names(store))
    _behavior(store, replay_on_resume=True)

    result, bucket, _ = await _stream(
        store, cwd=cwd, resume_id=sid, resume_prompt="本轮新问题"
    )
    assert result.error_code == "" and result.session_reused is True
    assert result.session_id == sid
    # 即使异常 peer 在 resume 阶段回放了旧 update，也不能流入本轮文本
    assert bucket["text"] == ["新内容:本轮新问题"]
    assert _names(store)[before:] == [
        "initialize",
        "session/list",
        "session/resume",
        "session/prompt",
        "session/close",
    ]

    # 记录损坏（daemon 传进来的 resume_error）在 initialize 后直接失败，不 list/resume/new
    store2 = tmp_path / "dsh-store-2"
    guarded, guarded_bucket, _ = await _stream(
        store2, cwd=cwd, resume_id=sid, resume_error="上一轮会话记录损坏，无法恢复"
    )
    assert guarded.error_code == "reuse_failed"
    assert "记录损坏" in guarded.stderr or "记录损坏" in guarded.stderr
    assert guarded_bucket.get("text", []) == []
    assert _names(store2) == ["initialize"]


# --- daemon：跨 Listener 重启持久化映射，显式清记录后才新开 --------------------


def _daemon(
    monkeypatch: pytest.MonkeyPatch,
    listener_mod: Any,
    client: ReuseClient,
    workdir: Path,
) -> Any:
    monkeypatch.setattr(
        listener_mod,
        "detect_adapter",
        lambda cli, configured="": {
            "available": True,
            "path": "/fake/dsh-acp",
            "kind": "dsh",
            "version": "0.3.0-rc.4",
            "reason": "fake",
            "source": "PATH",
        },
    )
    listener = listener_mod.Listener(
        listener_mod.ListenerConfig(agent_id=AGENT_7, cli="dsh", workdir=workdir, transport="acp")
    )
    listener.client = client

    async def fake_context(*args: Any, **kwargs: Any) -> tuple[Any, Any, str]:
        return (
            _ctx(event_payload={"batch_id": "dsh-turn"}),
            EventDelta(window=2, new=2, since_last_wake=True),
            "rk:dsh",
        )

    listener._context = fake_context  # type: ignore[method-assign]
    return listener


def _item(session_id: str = "wake:91", run_id: int = 46) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "run_id": run_id,
        "agent_id": AGENT_7,
        "event_type": "chat.message",
        "event_payload": {"batch_id": "dsh-turn"},
    }


async def test_daemon_dsh_restart_resumes_and_explicit_new_starts_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agent.listener import daemon as listener_mod

    cwd = tmp_path / "arena-agent"
    cwd.mkdir()
    store = tmp_path / "dsh-store"
    calls: list[dict[str, Any]] = []
    real_run = listener_mod.run_acp_streaming

    async def wrapped(**kwargs: Any) -> RunResult:
        calls.append(kwargs)
        kwargs["command"] = (sys.executable, str(SCRIPT), str(store))
        return await real_run(**kwargs)

    monkeypatch.setattr(listener_mod, "run_acp_streaming", wrapped)
    client1 = ReuseClient()
    listener1 = _daemon(monkeypatch, listener_mod, client1, cwd)
    outcome1 = await listener1._run_session(_item())
    assert outcome1 is not None and outcome1.outcome == "acted"
    raw1 = client1.sessions[session_key("dsh")]
    record1 = decode_record(raw1)
    assert record1 is not None and record1.session_id
    sid = record1.session_id
    assert calls[0]["resume_session_id"] == ""
    assert record1.turns == 1
    assert _names(store) == ["initialize", "session/new", "session/prompt", "session/close"]

    # 跨 Listener 重启：只带同一 client 的持久记录（新进程/新 store 目录），必须 list+resume同一 sid
    client2 = ReuseClient(dict(client1.sessions))
    listener2 = _daemon(monkeypatch, listener_mod, client2, cwd)
    outcome2 = await listener2._run_session(_item("wake:92", 47))
    assert outcome2 is not None and outcome2.outcome == "acted"
    assert calls[1]["resume_session_id"] == sid
    record2 = decode_record(client2.sessions[session_key("dsh")])
    assert record2 is not None and record2.session_id == sid and record2.turns == 2
    names = _names(store)
    assert names.count("session/new") == 1
    assert names.count("session/resume") == 1
    resumed = next(m for m in _methods(store) if m["method"] == "session/resume")
    assert resumed["params"]["sessionId"] == sid

    # 用户显式 /new：清掉记录后下一轮才新建，且新 session id 不同于旧 sid
    client2.sessions[session_key("dsh")] = ""
    outcome3 = await listener2._run_session(_item("wake:93", 48))
    assert outcome3 is not None and outcome3.outcome == "acted"
    assert calls[2]["resume_session_id"] == ""
    record3 = decode_record(client2.sessions[session_key("dsh")])
    assert record3 is not None and record3.session_id != sid
    assert _names(store).count("session/new") == 2
