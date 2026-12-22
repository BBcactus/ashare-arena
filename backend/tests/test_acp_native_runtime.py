"""Native ACP 常驻运行时测试：用隔离假 provider adapter 驱动真实子进程协议。

覆盖：每 Agent 常驻进程跨轮复用、同会话不重开/恢复、流式与工具回合、
权限档位真实能力（默认 full 需广告并 set_mode、缺 full 降级 partial、受限轮按闸兼容集
裁决、无 close 能力时清理只发 cancel 且丢弃达阈值回收常驻进程、DSH 无模式 partial 且逐请求选最宽显式 allow）、
建会话后失败（权限闸 / 进程退出 / 握手超时 / 非协议异常）与 prompt 阶段进程退出/硬超时
一律不再上报本轮会话、
取消、context usage_update 透传、认证要求（`authRequired` `Authentication required`）fail-closed、
广告 `authMethods` 不阻断、退出清理。不触真实 CLI、真实服务或真实数据库。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from app.agent.domain.model_selection import MODEL_RESET_FAILED_CODE
from app.agent.listener.acp.native_runtime import (
    _NativeConnection,
    close_native_acp_runtimes,
    native_runtime_count,
    run_native_acp_streaming,
)
from app.agent.listener.acp.transport import arena_mcp_servers
from app.agent.listener.runner import RunResult
from app.agent.listener.usage import TokenUsage

_FAKE_NATIVE = r"""
import json, os, sys, time

sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

LOG = sys.argv[1]
MODE = sys.argv[2]
CLI = sys.argv[3] if len(sys.argv) > 3 else "claude"

def log(event):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

log({"event": "spawn", "pid": os.getpid(), "mode": MODE, "cli": CLI})
sys.stderr.write(
    "(node:123) [CLAUDE_SDK_CAN_USE_TOOL_SHADOWED] Warning: canUseTool will not be invoked\n"
    "[llm-deepseek-account] model listing from https://api.deepseek.com/models loaded 2 model(s), skipped 0 row(s)\n"
    "claude auth status did not answer within 5 s; the identity is not refreshed\n"
)
sys.stderr.flush()

configs = [
    {"id": "model", "name": "Model", "type": "select", "currentValue": "m1",
     "options": [{"value": "m1"}, {"value": "m2"}]},
    {"id": "reasoning_effort", "name": "Reasoning effort", "type": "select",
     "currentValue": "low", "options": [{"value": "low"}, {"value": "high"}]},
]
if MODE == "claude_full":
    modes = ["default", "acceptEdits", "plan", "auto", "bypassPermissions"]
elif MODE == "full_only":
    # 只广告 full：受限轮（本地工具/出网限制）找不到会走 request_permission 的模式。
    modes = ["bypassPermissions"]
elif MODE in ("accept_edits_only", "no_resume_gate_retry"):
    # 只广告自动放行模式：受限轮 fail-closed；后者无恢复能力，用于换头重试回归。
    modes = ["acceptEdits", "auto"]
elif MODE == "codex_agent_only":
    # codex 只广告 agent（自动审查）：本地工具全禁时没有闸兼容模式。
    modes = ["agent"]
elif MODE in ("no_close_auto_only", "close_error_auto_only", "close_hang_auto_only"):
    # 只广告自动放行模式（受限轮 fail-closed）。no_close_auto_only 不广告 session/close：
    # 清理只能 session/cancel，用于钉住文档承诺的会话生命周期边界（R4-3）；
    # close_error_auto_only 广告 close 但 session/close 回 JSON-RPC error（R6 P3-1）；
    # close_hang_auto_only 广告 close 但 session/close 不回包，等用例取消本轮任务（R7 P2）。
    modes = ["acceptEdits", "auto"]
elif MODE in ("exit_after_new", "set_mode_hangs", "prompt_exit", "ignore_cancel",
              "cutoff_usage"):
    # 建会话后、发 prompt 前的进程级失败（exit_after_new/set_mode_hangs）：
    # 会话号随进程没掉，不得再上报（P2-2）；prompt_exit 是 prompt 已发出后进程退出（R5-5）。
    # ignore_cancel 是软超时收尾失败回落硬杀（P3-6）；cutoff_usage 是流式用量触发
    # token_limit 截断后 abort 进程（同 P3-6 口径）。
    # 广告 full 是为了让 set_mode 落在 prompt 之前。
    modes = ["bypassPermissions", "default"]
elif MODE == "plan_no_default":
    # 广告 plan 但不广告 default：plan 不在闸兼容集，受限轮必须 fail-closed。
    modes = ["plan", "acceptEdits", "auto"]
elif MODE in ("codex_partial", "auth"):
    modes = ["read-only", "workspace-write", "agent"]
elif MODE == "notify":
    modes = ["default", "plan"]
else:
    modes = []

state = {"sid": "", "current_mode": modes[0] if modes else "", "pending": None, "pending_kind": ""}

def update(payload):
    send({"jsonrpc": "2.0", "method": "session/update",
          "params": {"sessionId": state["sid"], "update": payload}})

def finish_prompt(option_id):
    update({"sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "permission=" + option_id}})
    update({"sessionUpdate": "usage_update", "used": 7000, "size": 200000})
    send({"jsonrpc": "2.0", "id": state["pending"], "result": {
        "stopReason": "end_turn",
        "usage": {"inputTokens": 11, "outputTokens": 7, "totalTokens": 18},
    }})
    state["pending"] = None

for raw in sys.stdin:
    msg = json.loads(raw)
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}
    if method is None:
        log({"event": "response", "id": mid, "result": msg.get("result")})
        if state.get("pending_kind") == "permission" and mid == 9001 and state.get("pending"):
            result = msg.get("result") or {}
            outcome = result.get("outcome") or {}
            if outcome.get("outcome") == "selected":
                finish_prompt(str(outcome.get("optionId") or ""))
            else:
                send({"jsonrpc": "2.0", "id": state["pending"], "result": {
                    "stopReason": "cancelled"}})
                state["pending"] = None
            state["pending_kind"] = ""
        continue
    log({"event": "method", "method": method, "params": params})
    if method == "initialize":
        auth = [{"id": "claude-login", "name": "Claude login", "type": "terminal"}]
        caps = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }
        if MODE in ("no_resume", "no_resume_new_auth_once", "no_resume_gate_retry"):
            # 无恢复能力：活跃会话头变化只能新建会话，历史会话恢复必须明确失败。
            caps["sessionCapabilities"] = {"close": {}}
        if MODE == "no_close_auto_only":
            # 无 session/close 能力：失败轮清理只能退到 session/cancel。
            caps["sessionCapabilities"] = {"resume": {}}
        if MODE in ("auth_required", "auth_prompt", "auth_required_resume"):
            caps["sessionCapabilities"]["systemPrompt"] = {}
        if MODE not in ("auth", "auth_required", "auth_prompt", "auth_required_resume"):
            auth = []
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": 1,
            "authMethods": auth,
            "agentCapabilities": caps,
            "agentInfo": {"name": "fake-native", "version": "0.1"},
        }})
    elif method == "session/new":
        if MODE == "auth_required":
            send({"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32000, "message": "Authentication required"}})
            continue
        if MODE in ("no_resume", "no_resume_new_auth_once", "load_fails",
                    "no_resume_gate_retry"):
            state["new_seq"] = state.get("new_seq", 0) + 1
            if MODE == "no_resume_new_auth_once" and state["new_seq"] == 2:
                send({"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32000, "message": "Authentication required"}})
                continue
            if MODE == "no_resume_gate_retry" and state["new_seq"] >= 3:
                # 前两次只广告自动放行模式（受限轮 fail-closed），
                # 第三次补回 default，让换头后的新会话能通过权限闸。
                modes[:] = ["default", "acceptEdits", "auto"]
            state["sid"] = f"sess-native-{MODE}-{state['new_seq']}"
        else:
            state["sid"] = "sess-native-" + MODE
        result = {"sessionId": state["sid"], "configOptions": configs}
        if modes:
            result["modes"] = {
                "availableModes": [{"id": m, "name": m} for m in modes],
                "currentModeId": state["current_mode"],
            }
        send({"jsonrpc": "2.0", "id": mid, "result": result})
        if MODE == "exit_after_new":
            # 回完 session/new 就没了：本轮的会话号随进程一起失效。
            sys.exit(0)
    elif method in ("session/resume", "session/load"):
        if MODE == "auth_required_resume":
            send({"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32000, "message": "Authentication required"}})
            continue
        if MODE == "load_fails":
            # 非认证错误：活跃会话的挂载刷新可以回退新建；历史会话必须明确失败。
            send({"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32000, "message": "session not resumable"}})
            continue
        if MODE == "resume_rejects_second" and params.get("sessionId") == "sess-A":
            send({"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32000, "message": "session not resumable"}})
            continue
        state["sid"] = params.get("sessionId") or "sess-resumed"
        result = {"sessionId": state["sid"], "configOptions": configs}
        if modes:
            result["modes"] = {
                "availableModes": [{"id": m, "name": m} for m in modes],
                "currentModeId": state["current_mode"],
            }
        send({"jsonrpc": "2.0", "id": mid, "result": result})
    elif method == "session/close":
        if MODE == "close_error_auto_only":
            # 广告了 close 能力但调用失败：adapter 侧会话未必清掉（R6 P3-1）。
            send({"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32000, "message": "close failed"}})
        elif MODE == "close_hang_auto_only":
            # 不回包：清理 RPC 一直挂着，等用例取消本轮任务（R7 P2）。
            continue
        else:
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "session/set_mode":
        if MODE == "set_mode_hangs":
            # 不回包：让 set_mode 走到握手超时，会话已建但 prompt 未发。
            continue
        target = str(params.get("modeId") or "")
        if target not in modes:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602,
                  "message": "bad mode " + target}})
        else:
            state["current_mode"] = target
            send({"jsonrpc": "2.0", "id": mid, "result": {"modes": {
                "availableModes": [{"id": m, "name": m} for m in modes],
                "currentModeId": target}}})
    elif method == "session/set_config_option":
        cid = params.get("configId")
        value = params.get("value")
        allowed = {o["value"] for c in configs if c["id"] == cid for o in c["options"]}
        if value not in allowed:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602,
                  "message": "bad config value"}})
        else:
            for c in configs:
                if c["id"] == cid:
                    c["currentValue"] = value
            send({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": configs}})
    elif method == "session/prompt":
        if MODE == "notify":
            state["pending"] = mid
            configs[0]["currentValue"] = "m2"
            update({"sessionUpdate": "config_option_update", "configOptions": configs})
            update({"sessionUpdate": "current_mode_update", "currentModeId": "plan"})
            update({"sessionUpdate": "available_commands_update",
                    "availableCommands": [{"name": "review", "description": "Review"}]})
            update({"sessionUpdate": "future_unknown_update", "x": 1})
            update({"sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "notified"}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
            state["pending"] = None
            continue
        if MODE == "prompt_exit":
            # prompt 已发出后进程退出：本轮新建的会话号随进程一起失效（R5-5）。
            sys.exit(0)
        if MODE == "ignore_cancel":
            # 不回包、也不理会软超时的 session/cancel：逼出收尾失败后的回落硬杀（P3-6）。
            state["pending"] = mid
            continue
        if MODE == "cutoff_usage":
            # 流式 usage_update 带分项计量并超出 token_limit：轮后 abort 进程，会话号失效。
            update({"sessionUpdate": "usage_update", "used": 7000, "size": 200000,
                    "_meta": {"quota": {"token_count": {
                        "inputTokens": 80, "outputTokens": 40, "totalTokens": 120}}}})
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "stopReason": "end_turn",
                "usage": {"inputTokens": 80, "outputTokens": 40, "totalTokens": 120}}})
            state["pending"] = None
            continue
        if MODE == "auth_prompt":
            send({"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32000, "message": "Authentication required"}})
            continue
        text = ""
        for block in params.get("prompt") or []:
            text += str(block.get("text") or "")
        state["pending"] = mid
        if text.startswith("slow"):
            state["pending_kind"] = "slow"
            update({"sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "working"}})
        else:
            state["pending_kind"] = "permission"
            update({"sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "thinking"}})
            update({"sessionUpdate": "tool_call", "toolCallId": "call-1",
                    "title": "mcp__ashare-arena__quote_get", "kind": "other",
                    "status": "pending", "rawInput": {"code": "600000"}})
            opts = [
                {"optionId": "opt-always", "kind": "allow_always", "name": "Always"},
                {"optionId": "opt-once", "kind": "allow-once", "name": "Once"},
                {"optionId": "opt-deny", "kind": "reject_once", "name": "Deny"},
            ]
            if text.startswith("noallow"):
                opts = [{"optionId": "opt-deny", "kind": "reject_once", "name": "Deny"}]
            send({"jsonrpc": "2.0", "id": 9001, "method": "session/request_permission",
                  "params": {"sessionId": state["sid"],
                             "toolCall": {"toolCallId": "call-1",
                                          "title": "mcp__ashare-arena__quote_get",
                                          "kind": "other"},
                             "options": opts}})
    elif method == "session/cancel":
        if MODE == "ignore_cancel":
            continue
        if state.get("pending"):
            update({"sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "cancelled-marker"}})
            send({"jsonrpc": "2.0", "id": state["pending"],
                  "result": {"stopReason": "cancelled"}})
            state["pending"] = None
            state["pending_kind"] = ""

log({"event": "eof"})
"""


def _write_adapter(tmp_path: Path, mode: str, cli: str = "claude") -> tuple[str, ...]:
    script = tmp_path / "fake_native_acp.py"
    script.write_text(_FAKE_NATIVE, encoding="utf-8")
    log = tmp_path / f"events-{mode}.jsonl"
    return (sys.executable, str(script), str(log), mode, cli)


def _events(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _log_path(command: tuple[str, ...]) -> Path:
    return Path(command[2])


async def _collect(bucket: list, value) -> None:
    bucket.append(value)


@pytest.fixture(autouse=True)
async def _clean_runtime():
    yield
    await close_native_acp_runtimes()
    assert native_runtime_count() == 0


async def test_native_runtime_reuses_single_process_and_session_across_turns(
    tmp_path: Path,
) -> None:
    command = _write_adapter(tmp_path, "claude_full")
    texts: list[str] = []
    thinking: list[str] = []
    tools: list[dict[str, Any]] = []
    usage_events: list[dict[str, Any]] = []
    usages: list[TokenUsage] = []

    seen_sessions: list[str] = []

    async def on_system_prompt(state) -> None:
        seen_sessions.append(state.context_session_id)

    first = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="first turn",
        cwd=tmp_path,
        mcp_servers=arena_mcp_servers("http://127.0.0.1:8700", api_key="k", session_id="t1"),
        timeout=20,
        allow_web=True,
        on_text=lambda t: _collect(texts, t),
        on_thinking=lambda t: _collect(thinking, t),
        on_tool_call=lambda p: _collect(tools, p),
        on_usage_event=lambda p: _collect(usage_events, p),
        on_usage=lambda u: _collect(usages, u),
        on_system_prompt=on_system_prompt,
    )
    assert first.ok, first.stderr
    assert first.stderr == ""
    assert "[CLAUDE_SDK_CAN_USE_TOOL_SHADOWED]" in first.debug_stderr
    assert first.session_id == "sess-native-claude_full"
    assert first.prompt_started is True
    assert first.permission_mode_requested == "bypassPermissions"
    assert first.permission_mode == "bypassPermissions"
    assert first.permission_mode_status == "in_effect"
    # 默认 full 必须调用 session/set_mode(bypassPermissions) 并核对 currentModeId
    evs = _events(_log_path(command))
    set_modes = [e for e in evs if e["event"] == "method" and e["method"] == "session/set_mode"]
    assert set_modes and set_modes[0]["params"]["modeId"] == "bypassPermissions"
    assert thinking == ["thinking"]
    assert tools and tools[0]["name"] == "mcp__ashare-arena__quote_get"
    assert "permission=opt-always" in "".join(texts), texts
    assert first.token_usage.measured is True
    assert first.token_usage.total == 18
    # context usage_update 完整 used/size 透传给 on_usage_event 与 TokenUsage
    assert usage_events and usage_events[-1]["context_used"] == 7000
    assert usage_events[-1]["context_size"] == 200000
    assert usage_events[-1]["context_source"] == "acp_usage_update"
    assert first.token_usage.context_used == 7000
    assert first.token_usage.context_size == 200000
    assert usages and usages[-1].context_used == 7000

    # 第二轮同一 Agent 环境、但 wake 变了（X-Arena-Session 从 t1 → t2）：必须复用
    # 同一个常驻进程与同一个 session，并把新头重新下发给 adapter。
    second = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="second turn",
        cwd=tmp_path,
        resume_session_id=first.session_id,
        resume_prompt="second resumed",
        mcp_servers=arena_mcp_servers("http://127.0.0.1:8700", api_key="k", session_id="t2"),
        timeout=20,
        allow_web=True,
        on_text=lambda t: _collect(texts, t),
    )
    assert second.ok, second.stderr
    assert second.session_reused is True
    assert second.session_id == first.session_id
    evs = _events(_log_path(command))
    spawns = [e for e in evs if e["event"] == "spawn"]
    assert len(spawns) == 1
    news = [e for e in evs if e["event"] == "method" and e["method"] == "session/new"]
    assert len(news) == 1
    assert news[0]["params"]["_meta"] == {
        "claudeCode": {
            "options": {"settings": {"disableAllHooks": True}, "strictMcpConfig": True}
        }
    }
    assert news[0]["params"]["mcpServers"][0]["headers"] == [
        {"name": "Authorization", "value": "Bearer k"},
        {"name": "X-Arena-Session", "value": "t1"},
    ]
    # 头变了 → 重走 session/resume，把本轮头（t2）交给 adapter
    resumes = [
        e
        for e in evs
        if e["event"] == "method" and e["method"] in ("session/resume", "session/load")
    ]
    assert len(resumes) == 1
    assert resumes[0]["params"]["sessionId"] == first.session_id
    assert resumes[0]["params"]["mcpServers"][0]["headers"] == [
        {"name": "Authorization", "value": "Bearer k"},
        {"name": "X-Arena-Session", "value": "t2"},
    ]
    assert native_runtime_count() == 1
    assert seen_sessions[0] == first.session_id

    await close_native_acp_runtimes()
    assert native_runtime_count() == 0
    evs = _events(_log_path(command))
    assert any(e["event"] == "eof" for e in evs)


async def test_native_runtime_same_wake_reuses_session_without_reload(tmp_path: Path) -> None:
    """同一 wake 连续两轮（挂载完全一致）：纯内存复用，不重发 new/load/resume。"""
    command = _write_adapter(tmp_path, "claude_full")
    mcp = arena_mcp_servers("http://127.0.0.1:8700", api_key="k", session_id="wake:same")
    first = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="first",
        cwd=tmp_path,
        mcp_servers=mcp,
        timeout=20,
        allow_web=True,
    )
    assert first.ok, first.stderr
    second = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="again",
        cwd=tmp_path,
        resume_session_id=first.session_id,
        resume_prompt="again",
        mcp_servers=mcp,
        timeout=20,
        allow_web=True,
    )
    assert second.ok, second.stderr
    assert second.session_reused is True
    assert second.session_id == first.session_id
    methods = [e["method"] for e in _events(_log_path(command)) if e["event"] == "method"]
    assert methods.count("session/new") == 1
    assert "session/resume" not in methods
    assert "session/load" not in methods
    assert methods.count("session/prompt") == 2


@pytest.mark.parametrize(
    ("local_tools_allowed", "allow_web"),
    [(True, False), (False, True), (False, False)],
)
async def test_native_runtime_restricted_turn_never_selects_full(
    tmp_path: Path, local_tools_allowed: bool, allow_web: bool
) -> None:
    """有本地工具/出网限制时不得用 full（full 不发 request_permission，闸会失效）。"""
    command = _write_adapter(tmp_path, "claude_full")
    texts: list[str] = []
    result = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="restricted turn",
        cwd=tmp_path,
        timeout=20,
        local_tools_allowed=local_tools_allowed,
        allow_web=allow_web,
        on_text=lambda t: _collect(texts, t),
    )
    assert result.ok, result.stderr
    assert result.permission_mode_requested != "bypassPermissions"
    assert result.permission_mode == "default"
    assert result.permission_mode_status == "partial"
    assert "full 模式" in result.permission_mode_detail
    assert "自动放行模式" in result.permission_mode_detail
    assert "工具闸无法执行" in result.permission_mode_detail
    evs = _events(_log_path(command))
    set_modes = [
        e["params"]["modeId"]
        for e in evs
        if e["event"] == "method" and e["method"] == "session/set_mode"
    ]
    assert set_modes == ["default"]
    # 降档后允许集自然落到 allow_once（permission_allow_policy 按受限模式判定）。
    assert "permission=opt-once" in "".join(texts)


async def test_native_runtime_explicit_full_is_downgraded_when_restricted(
    tmp_path: Path,
) -> None:
    """owner 显式选了 full 也一样：限制轮必须降档，不能静默绕开工具闸。"""
    command = _write_adapter(tmp_path, "claude_full")
    result = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="restricted turn",
        cwd=tmp_path,
        timeout=20,
        permission_mode="bypassPermissions",
        permission_mode_default=False,
        allow_web=False,
    )
    assert result.ok, result.stderr
    assert result.permission_mode == "default"
    assert result.permission_mode_status == "partial"


async def test_native_runtime_gate_without_restricted_mode_fails_closed(
    tmp_path: Path,
) -> None:
    """adapter 只广告 full：限制轮没有可用受限模式 → 明确错误码，绝不静默用 full。"""
    command = _write_adapter(tmp_path, "full_only", cli="claude")
    result = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="restricted turn",
        cwd=tmp_path,
        timeout=20,
        allow_web=False,
    )
    assert result.ok is False
    assert result.error_code == "permission_gate_unavailable"
    assert result.prompt_started is False
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""
    assert "full 模式" in result.stderr and "fail-closed" in result.stderr
    methods = [e["method"] for e in _events(_log_path(command)) if e["event"] == "method"]
    assert "session/close" in methods
    assert "session/prompt" not in methods


async def test_native_runtime_gate_plan_only_advertised_fails_closed(tmp_path: Path) -> None:
    """claude 只广告 plan（无 default）：plan 不在闸兼容集，受限轮明确失败（P3 R1 N-4）。"""
    command = _write_adapter(tmp_path, "plan_no_default", cli="claude")
    result = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="restricted turn",
        cwd=tmp_path,
        timeout=20,
        allow_web=False,
    )
    assert result.ok is False
    assert result.error_code == "permission_gate_unavailable"
    assert result.prompt_started is False
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""
    assert "fail-closed" in result.stderr


async def test_native_runtime_gate_default_advertised_picks_default_over_plan(
    tmp_path: Path,
) -> None:
    """广告 default/plan/acceptEdits/auto：受限轮仍选 default，不是 plan。"""
    command = _write_adapter(tmp_path, "claude_full")
    result = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="restricted turn",
        cwd=tmp_path,
        timeout=20,
        allow_web=False,
    )
    assert result.ok, result.stderr
    assert result.permission_mode_requested == "default"
    assert result.permission_mode == "default"
    assert result.permission_mode_status == "partial"
    evs = _events(_log_path(command))
    set_modes = [
        e["params"]["modeId"]
        for e in evs
        if e["event"] == "method" and e["method"] == "session/set_mode"
    ]
    assert set_modes == ["default"]


@pytest.mark.parametrize(
    ("cli", "permission_mode", "local_tools_allowed", "allow_web", "expected_mode"),
    [
        ("claude", "acceptEdits", False, True, "default"),
        ("claude", "auto", False, True, "default"),
        ("codex", "agent", False, True, "read-only"),
        ("codex", "workspace-write", False, True, "read-only"),
        ("codex", "agent", True, False, "workspace-write"),
    ],
)
async def test_native_runtime_explicit_auto_mode_downgraded_when_restricted(
    tmp_path: Path,
    cli: str,
    permission_mode: str,
    local_tools_allowed: bool,
    allow_web: bool,
    expected_mode: str,
) -> None:
    """显式自动放行模式在限制轮同样降档（P1 R1 N-2，native 路径）。"""
    adapter_mode = "claude_full" if cli == "claude" else "codex_partial"
    command = _write_adapter(tmp_path, adapter_mode, cli=cli)
    result = await run_native_acp_streaming(
        cli=cli,
        command=command,
        prompt="restricted turn",
        cwd=tmp_path,
        timeout=20,
        permission_mode=permission_mode,
        permission_mode_default=False,
        local_tools_allowed=local_tools_allowed,
        allow_web=allow_web,
    )
    assert result.ok, result.stderr
    assert result.permission_mode_requested == expected_mode
    assert result.permission_mode == expected_mode
    assert result.permission_mode_status == "partial"
    assert f"'{permission_mode}'" in result.permission_mode_detail
    evs = _events(_log_path(command))
    set_modes = [
        e["params"]["modeId"]
        for e in evs
        if e["event"] == "method" and e["method"] == "session/set_mode"
    ]
    assert set_modes == [expected_mode]


@pytest.mark.parametrize(
    ("cli", "permission_mode", "local_tools_allowed", "allow_web"),
    [
        ("claude", "acceptEdits", False, True),
        ("claude", "auto", True, False),
        ("codex", "agent", False, True),
    ],
)
async def test_native_runtime_explicit_auto_mode_only_advertised_fails_closed(
    tmp_path: Path,
    cli: str,
    permission_mode: str,
    local_tools_allowed: bool,
    allow_web: bool,
) -> None:
    """显式自动模式且无闸兼容模式可选 → fail-closed，session 上报已清空。"""
    adapter_mode = "accept_edits_only" if cli == "claude" else "codex_agent_only"
    command = _write_adapter(tmp_path, adapter_mode, cli=cli)
    result = await run_native_acp_streaming(
        cli=cli,
        command=command,
        prompt="restricted turn",
        cwd=tmp_path,
        timeout=20,
        permission_mode=permission_mode,
        permission_mode_default=False,
        local_tools_allowed=local_tools_allowed,
        allow_web=allow_web,
    )
    assert result.ok is False
    assert result.error_code == "permission_gate_unavailable"
    assert result.prompt_started is False
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""
    assert f"'{permission_mode}'" in result.stderr


@pytest.mark.parametrize(
    ("cli", "permission_mode", "local_tools_allowed", "allow_web"),
    [
        ("claude", "default", False, False),
        ("codex", "read-only", False, True),
        ("codex", "read-only", True, False),
    ],
)
async def test_native_runtime_explicit_gate_compatible_mode_unchanged(
    tmp_path: Path,
    cli: str,
    permission_mode: str,
    local_tools_allowed: bool,
    allow_web: bool,
) -> None:
    """显式 claude default / codex read-only：受限轮原样生效，status 不是 partial。"""
    adapter_mode = "claude_full" if cli == "claude" else "codex_partial"
    command = _write_adapter(tmp_path, adapter_mode, cli=cli)
    result = await run_native_acp_streaming(
        cli=cli,
        command=command,
        prompt="restricted turn",
        cwd=tmp_path,
        timeout=20,
        permission_mode=permission_mode,
        permission_mode_default=False,
        local_tools_allowed=local_tools_allowed,
        allow_web=allow_web,
    )
    assert result.ok, result.stderr
    assert result.permission_mode_requested == permission_mode
    assert result.permission_mode == permission_mode
    assert result.permission_mode_status == "in_effect"
    assert result.permission_mode_detail == ""


@pytest.mark.parametrize(
    ("cli", "permission_mode"),
    [
        ("claude", "acceptEdits"),
        ("claude", "auto"),
        ("codex", "agent"),
    ],
)
async def test_native_runtime_unrestricted_explicit_auto_mode_allowed(
    tmp_path: Path, cli: str, permission_mode: str
) -> None:
    """无限制轮：显式自动放行模式原样生效，不降档（P1 R1 N-2）。"""
    adapter_mode = "claude_full" if cli == "claude" else "codex_partial"
    command = _write_adapter(tmp_path, adapter_mode, cli=cli)
    result = await run_native_acp_streaming(
        cli=cli,
        command=command,
        prompt="hi",
        cwd=tmp_path,
        timeout=20,
        permission_mode=permission_mode,
        permission_mode_default=False,
        local_tools_allowed=True,
        allow_web=True,
    )
    assert result.ok, result.stderr
    assert result.permission_mode_requested == permission_mode
    assert result.permission_mode == permission_mode
    assert result.permission_mode_status == "in_effect"
    assert result.permission_mode_detail == ""


@pytest.mark.parametrize(
    ("local_tools_allowed", "allow_web", "expected_mode"),
    [(False, True, "read-only"), (True, False, "workspace-write")],
)
async def test_native_runtime_codex_restricted_downgrades_to_gate_compatible_mode(
    tmp_path: Path,
    local_tools_allowed: bool,
    allow_web: bool,
    expected_mode: str,
) -> None:
    """codex 三档广告：本地工具全禁 → read-only；仅禁网 → workspace-write。"""
    command = _write_adapter(tmp_path, "codex_partial", cli="codex")
    result = await run_native_acp_streaming(
        cli="codex",
        command=command,
        prompt="restricted codex turn",
        cwd=tmp_path,
        timeout=20,
        local_tools_allowed=local_tools_allowed,
        allow_web=allow_web,
    )
    assert result.ok, result.stderr
    assert result.permission_mode_requested == expected_mode
    assert result.permission_mode == expected_mode
    assert result.permission_mode_status == "partial"
    assert "自动放行模式" in result.permission_mode_detail
    evs = _events(_log_path(command))
    set_modes = [
        e["params"]["modeId"]
        for e in evs
        if e["event"] == "method" and e["method"] == "session/set_mode"
    ]
    assert set_modes == [expected_mode]


async def test_native_runtime_default_full_downgrades_to_partial_when_not_advertised(
    tmp_path: Path,
) -> None:
    command = _write_adapter(tmp_path, "codex_partial", cli="codex")
    result = await run_native_acp_streaming(
        cli="codex",
        command=command,
        prompt="hi",
        cwd=tmp_path,
        timeout=20,
        allow_web=True,
    )
    assert result.ok, result.stderr
    assert result.permission_mode_requested == "agent-full-access"
    assert result.permission_mode == "agent"
    assert result.permission_mode_status == "partial"
    assert "未被 adapter 广告" in result.permission_mode_detail
    evs = _events(_log_path(command))
    set_modes = [e for e in evs if e["event"] == "method" and e["method"] == "session/set_mode"]
    assert [e["params"]["modeId"] for e in set_modes] == ["agent"]


async def test_native_runtime_dsh_no_modes_is_partial_and_context_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    command = _write_adapter(tmp_path, "dsh", cli="dsh")
    usages: list[dict[str, Any]] = []
    texts: list[str] = []
    with caplog.at_level("INFO"):
        result = await run_native_acp_streaming(
            cli="dsh",
            command=command,
            prompt="hi",
            cwd=tmp_path,
            timeout=20,
            on_text=lambda t: _collect(texts, t),
            on_usage_event=lambda p: _collect(usages, p),
        )
    assert result.ok, result.stderr
    assert "permission=opt-always" in "".join(texts)
    assert "policy=dsh_explicit_allow" in caplog.text
    assert result.permission_mode_requested == ""
    assert result.permission_mode_status == "partial"
    assert "request_permission" in result.permission_mode_detail
    assert result.available_permission_modes == []
    assert result.token_usage.context_used == 7000
    assert result.token_usage.context_size == 200000
    assert usages[-1]["context_source"] == "acp_usage_update"
    evs = _events(_log_path(command))
    assert not any(e["event"] == "method" and e["method"] == "session/set_mode" for e in evs)


async def test_native_runtime_dsh_resume_and_config_options(tmp_path: Path) -> None:
    command = _write_adapter(tmp_path, "dsh", cli="dsh")
    result = await run_native_acp_streaming(
        cli="dsh",
        command=command,
        prompt="again",
        cwd=tmp_path,
        resume_session_id="previous-session",
        resume_prompt="resumed prompt",
        timeout=20,
        config_values={"model": "m2", "reasoning_effort": "high"},
    )
    assert result.ok, result.stderr
    assert result.session_reused is True
    assert result.session_id == "previous-session"
    by_id = {item["id"]: item for item in result.config_options}
    assert by_id["model"]["currentValue"] == "m2"
    assert by_id["reasoning_effort"]["currentValue"] == "high"
    evs = _events(_log_path(command))
    methods = [e["method"] for e in evs if e["event"] == "method"]
    assert "session/resume" in methods
    assert methods.count("session/set_config_option") == 2
    resume = next(
        e for e in evs
        if e["event"] == "method" and e["method"] in ("session/resume", "session/load")
    )
    assert "_meta" not in resume["params"]


async def test_native_runtime_claude_resume_sends_isolation_meta(tmp_path: Path) -> None:
    command = _write_adapter(tmp_path, "claude_full", cli="claude")
    result = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="again",
        cwd=tmp_path,
        resume_session_id="previous-session",
        resume_prompt="resumed prompt",
        timeout=20,
    )
    assert result.ok, result.stderr
    assert result.session_reused is True
    evs = _events(_log_path(command))
    resume = next(
        e for e in evs
        if e["event"] == "method" and e["method"] in ("session/resume", "session/load")
    )
    assert resume["params"]["_meta"] == {
        "claudeCode": {
            "options": {"settings": {"disableAllHooks": True}, "strictMcpConfig": True}
        }
    }


async def test_native_runtime_new_override_captures_local_default_then_resets(
    tmp_path: Path,
) -> None:
    """新建会话先记录 set_config_option 之前的本地默认；复用轮 config_reset 可显式重置回去。"""
    command = _write_adapter(tmp_path, "dsh", cli="dsh")
    first = await run_native_acp_streaming(
        cli="dsh",
        command=command,
        prompt="first",
        cwd=tmp_path,
        timeout=20,
        config_values={"model": "m2"},
    )
    assert first.ok, first.stderr
    assert first.session_created is True
    assert first.session_reused is False
    assert first.config_defaults == {"model": "m1"}
    assert first.config_override_applied is True
    by_id = {item["id"]: item for item in first.config_options}
    assert by_id["model"]["currentValue"] == "m2"

    second = await run_native_acp_streaming(
        cli="dsh",
        command=command,
        prompt="again",
        cwd=tmp_path,
        resume_session_id=first.session_id,
        resume_prompt="resumed prompt",
        timeout=20,
        config_values={"model": "m1"},
        config_reset=True,
    )
    assert second.ok, second.stderr
    assert second.session_reused is True
    assert second.session_created is False
    assert second.config_override_applied is False
    assert second.config_defaults == {}
    by_id = {item["id"]: item for item in second.config_options}
    assert by_id["model"]["currentValue"] == "m1"

    evs = _events(_log_path(command))
    sets = [
        e["params"] for e in evs
        if e["event"] == "method" and e["method"] == "session/set_config_option"
    ]
    assert [p["value"] for p in sets] == ["m2", "m1"]


async def test_native_runtime_reset_failure_is_model_reset_failed(tmp_path: Path) -> None:
    command = _write_adapter(tmp_path, "dsh", cli="dsh")
    first = await run_native_acp_streaming(
        cli="dsh",
        command=command,
        prompt="first",
        cwd=tmp_path,
        timeout=20,
        config_values={"model": "m2"},
    )
    assert first.ok, first.stderr
    failed = await run_native_acp_streaming(
        cli="dsh",
        command=command,
        prompt="again",
        cwd=tmp_path,
        resume_session_id=first.session_id,
        resume_prompt="resumed prompt",
        timeout=20,
        config_values={"model": "not-allowed"},
        config_reset=True,
    )
    assert not failed.ok
    assert failed.error_code == MODEL_RESET_FAILED_CODE
    assert failed.prompt_started is False
    assert failed.active_session_id == first.session_id
    # 结构化错误进 stderr；adapter 原始 stderr 噪声只进 debug_stderr。
    assert failed.stderr
    assert "[llm-deepseek-account]" not in failed.stderr
    assert "[CLAUDE_SDK_CAN_USE_TOOL_SHADOWED]" not in failed.stderr
    assert "claude auth status did not answer" not in failed.stderr
    assert "[llm-deepseek-account]" in failed.debug_stderr
    assert "claude auth status did not answer" in failed.debug_stderr


async def test_native_runtime_explicit_unadvertised_mode_fails_closed(
    tmp_path: Path,
) -> None:
    command = _write_adapter(tmp_path, "codex_partial", cli="codex")
    result: RunResult = await run_native_acp_streaming(
        cli="codex",
        command=command,
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        permission_mode="agent-full-access",
        permission_mode_default=False,
        # 无限制轮：显式未广告仍按原契约 fail-closed（有限制时另见 gate 用例）。
        allow_web=True,
    )
    assert not result.ok
    assert "不在 adapter 广告的 availableModes" in result.stderr
    assert result.prompt_started is False
    assert result.permission_mode_status == ""


async def test_native_runtime_advertised_auth_methods_do_not_block_turn(
    tmp_path: Path,
) -> None:
    """`initialize.authMethods` 非空只是能力广告，不阻断本轮（item 547）。"""
    command = _write_adapter(tmp_path, "auth", cli="codex")
    result = await run_native_acp_streaming(
        cli="codex",
        command=command,
        prompt="hi",
        cwd=tmp_path,
        timeout=20,
    )
    assert result.ok, result.stderr
    assert result.prompt_started is True
    methods = [e["method"] for e in _events(_log_path(command)) if e["event"] == "method"]
    assert methods[:2] == ["initialize", "session/new"]
    assert "session/prompt" in methods


async def test_native_runtime_auth_required_fails_closed_without_cli_fallback(
    tmp_path: Path,
) -> None:
    """adapter 以 `authRequired`（`Authentication required`）拒绝时 fail-closed：不走 CLI、不为 systemPrompt 重试。"""
    command = _write_adapter(tmp_path, "auth_required", cli="codex")
    result = await run_native_acp_streaming(
        cli="codex",
        command=command,
        prompt="hi",
        cwd=tmp_path,
        system_prompt="system",
        system_mode="auto",
        timeout=10,
    )
    assert not result.ok
    assert result.error_code == "auth"
    assert result.prompt_started is False
    assert result.session_id == ""
    assert "Authentication required" in result.stderr
    evs = _events(_log_path(command))
    methods = [e["method"] for e in evs if e["event"] == "method"]
    # 不为 systemPrompt 换参数再发一次 session/new
    assert methods == ["initialize", "session/new"]


async def test_native_runtime_auth_required_on_prompt_classified_as_auth(
    tmp_path: Path,
) -> None:
    command = _write_adapter(tmp_path, "auth_prompt", cli="codex")
    result = await run_native_acp_streaming(
        cli="codex",
        command=command,
        prompt="hi",
        cwd=tmp_path,
        timeout=20,
        # 该用例只测 prompt 期 auth 归类：不设工具限制，避免受限轮在无 modes 时 fail-closed。
        allow_web=True,
    )
    assert not result.ok
    assert result.error_code == "auth"
    assert result.prompt_started is True
    assert "Authentication required" in result.stderr


async def test_native_runtime_resume_auth_required_classified_as_auth(
    tmp_path: Path,
) -> None:
    command = _write_adapter(tmp_path, "auth_required_resume", cli="codex")
    result = await run_native_acp_streaming(
        cli="codex",
        command=command,
        prompt="hi",
        cwd=tmp_path,
        resume_session_id="previous-session",
        resume_prompt="again",
        timeout=10,
    )
    assert not result.ok
    assert result.error_code == "auth"
    assert result.session_reused is False
    assert "需要认证" in result.stderr
    methods = [e["method"] for e in _events(_log_path(command)) if e["event"] == "method"]
    assert methods == ["initialize", "session/resume"]


def _servers(tag: str) -> list[dict[str, Any]]:
    return arena_mcp_servers("http://127.0.0.1:8700", api_key="k", session_id=tag)


def _prompt_text_of(event: dict[str, Any]) -> str:
    text = ""
    for block in event["params"].get("prompt") or []:
        text += str(block.get("text") or "")
    return text


async def test_native_runtime_historical_session_resume_failure_is_not_silently_recreated(
    tmp_path: Path,
) -> None:
    """历史会话（非 active）恢复失败必须 reuse_failed，不静默新建（P1-2）。"""
    command = _write_adapter(tmp_path, "load_fails")
    first = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="first",
        cwd=tmp_path,
        mcp_servers=_servers("t1"),
        timeout=20,
        allow_web=True,
    )
    assert first.ok, first.stderr
    a_id = first.session_id
    # 再建会话 B：A 仍留在 self.sessions（历史会话），但 active 已变成 B。
    second = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="second",
        cwd=tmp_path,
        mcp_servers=_servers("t2"),
        timeout=20,
        allow_web=True,
    )
    assert second.ok, second.stderr
    assert second.session_id != a_id
    # 恢复历史会话 A：adapter load 非认证失败 → 必须明确 reuse_failed，不新建 C。
    third = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="third",
        cwd=tmp_path,
        resume_session_id=a_id,
        resume_prompt="resume A",
        mcp_servers=_servers("t3"),
        timeout=20,
        allow_web=True,
    )
    assert third.ok is False
    assert third.error_code == "reuse_failed"
    assert third.session_reused is False
    assert third.session_created is False
    assert "本轮未启动新会话" in third.stderr
    evs = _events(_log_path(command))
    news = [e for e in evs if e["event"] == "method" and e["method"] == "session/new"]
    assert len(news) == 2  # 只有 A、B；A 恢复失败没有新建 C
    prompts = [e for e in evs if e["event"] == "method" and e["method"] == "session/prompt"]
    assert len(prompts) == 2


async def test_native_runtime_load_failure_reports_no_created_session(tmp_path: Path) -> None:
    """恢复失败（`AcpResumeError`）轮的会话上报口径：既不报本轮新建，也不报本轮活跃（P2-2）。

    上一条用例只断到 `session_created`；这里把 `session_id` / `active_session_id` 一起钉住，
    防止恢复路径把待恢复（或已失败）的会话号当成本轮会话写进模型旁路状态。
    """
    command = _write_adapter(tmp_path, "load_fails")
    first = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="first",
        cwd=tmp_path,
        mcp_servers=_servers("t1"),
        timeout=20,
        allow_web=True,
    )
    assert first.ok, first.stderr
    second = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="second",
        cwd=tmp_path,
        mcp_servers=_servers("t2"),
        timeout=20,
        allow_web=True,
    )
    assert second.ok, second.stderr
    failed = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="third",
        cwd=tmp_path,
        resume_session_id=first.session_id,
        resume_prompt="resume A",
        mcp_servers=_servers("t3"),
        timeout=20,
        allow_web=True,
    )
    assert failed.ok is False
    assert failed.error_code == "reuse_failed"
    assert failed.prompt_started is False
    assert failed.session_reused is False
    assert failed.session_created is False
    assert failed.session_id == ""
    assert failed.active_session_id == ""
    # 失败轮之后，活跃会话仍是 B：旧记录不被恢复失败清掉
    after = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="fourth",
        cwd=tmp_path,
        resume_session_id=second.session_id,
        resume_prompt="incremental",
        mcp_servers=_servers("t2"),
        timeout=20,
        allow_web=True,
    )
    assert after.ok, after.stderr
    assert after.session_reused is True
    assert after.session_id == second.session_id


async def test_native_runtime_active_header_refresh_load_failure_falls_back_to_new_session(
    tmp_path: Path,
) -> None:
    """当前活跃会话换头时 load 非认证失败 → 回退新建会话（P1-4 分支覆盖）。"""
    command = _write_adapter(tmp_path, "load_fails")
    first = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="first",
        cwd=tmp_path,
        mcp_servers=_servers("t1"),
        timeout=20,
        allow_web=True,
    )
    assert first.ok, first.stderr
    second = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="second",
        cwd=tmp_path,
        resume_session_id=first.session_id,
        resume_prompt="incremental",
        mcp_servers=_servers("t2"),
        timeout=20,
        allow_web=True,
    )
    assert second.ok, second.stderr
    assert second.session_reused is False
    assert second.session_created is True
    assert second.session_id != first.session_id
    evs = _events(_log_path(command))
    news = [e for e in evs if e["event"] == "method" and e["method"] == "session/new"]
    assert len(news) == 2  # A + 回退新建的 B
    # 新建会话必须收到全量 prompt，不是续接用的增量 prompt
    prompts = [e for e in evs if e["event"] == "method" and e["method"] == "session/prompt"]
    assert "second" in _prompt_text_of(prompts[-1])
    assert "incremental" not in _prompt_text_of(prompts[-1])


async def test_native_runtime_active_header_refresh_without_resume_capability_creates_new_session(
    tmp_path: Path,
) -> None:
    """adapter 无恢复能力：活跃会话换头 → 新建会话，prompt 用全量而非增量（P1-4 分支）。"""
    command = _write_adapter(tmp_path, "no_resume")
    first = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="first",
        cwd=tmp_path,
        mcp_servers=_servers("t1"),
        timeout=20,
        allow_web=True,
    )
    assert first.ok, first.stderr
    second = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="full prompt body",
        cwd=tmp_path,
        resume_session_id=first.session_id,
        resume_prompt="incremental-only",
        mcp_servers=_servers("t2"),
        timeout=20,
        allow_web=True,
    )
    assert second.ok, second.stderr
    assert second.session_reused is False
    assert second.session_created is True
    assert second.session_id != first.session_id
    evs = _events(_log_path(command))
    news = [e for e in evs if e["event"] == "method" and e["method"] == "session/new"]
    assert len(news) == 2
    assert "session/resume" not in [e["method"] for e in evs if e["event"] == "method"]
    prompts = [e for e in evs if e["event"] == "method" and e["method"] == "session/prompt"]
    text = _prompt_text_of(prompts[-1])
    assert "full prompt body" in text
    assert "incremental-only" not in text


async def test_native_runtime_failed_new_session_keeps_old_record_for_retry(
    tmp_path: Path,
) -> None:
    """换头新建会话失败（auth）不得先删旧记录：重试仍能走到新建，而不是 reuse_unsupported（P1-3）。"""
    command = _write_adapter(tmp_path, "no_resume_new_auth_once")
    first = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="first",
        cwd=tmp_path,
        mcp_servers=_servers("t1"),
        timeout=20,
        allow_web=True,
    )
    assert first.ok, first.stderr
    a_id = first.session_id
    failed = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="second",
        cwd=tmp_path,
        resume_session_id=a_id,
        resume_prompt="incremental",
        mcp_servers=_servers("t2"),
        timeout=20,
        allow_web=True,
    )
    assert failed.ok is False
    assert failed.error_code == "auth"
    retry = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="third",
        cwd=tmp_path,
        resume_session_id=a_id,
        resume_prompt="incremental",
        mcp_servers=_servers("t3"),
        timeout=20,
        allow_web=True,
    )
    assert retry.ok, retry.stderr
    assert retry.error_code == ""
    assert retry.session_reused is False
    assert retry.session_created is True
    assert retry.session_id != a_id
    evs = _events(_log_path(command))
    news = [e for e in evs if e["event"] == "method" and e["method"] == "session/new"]
    assert len(news) == 3  # A 成功、第二次 auth 失败、重试成功


async def test_native_runtime_gate_fail_after_header_change_keeps_old_record_for_retry(
    tmp_path: Path,
) -> None:
    """换头新建会话后权限闸 fail-closed：旧记录与活跃会话必须保留，重试能新建而不是 reuse_unsupported（P2）。

    adapter 无恢复能力：活跃会话换头只能新建会话；若权限闸在建会话后失败，
    旧记录被提前删除就会让下一轮按原 session_id 重试直接报 reuse_unsupported。
    """
    command = _write_adapter(tmp_path, "no_resume_gate_retry")
    first = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="first",
        cwd=tmp_path,
        mcp_servers=_servers("t1"),
        timeout=20,
        allow_web=True,
    )
    assert first.ok, first.stderr
    a_id = first.session_id
    # 换头 + 限制轮：新建的第二个会话只广告 acceptEdits/auto → 闸 fail-closed
    failed = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="second",
        cwd=tmp_path,
        resume_session_id=a_id,
        resume_prompt="incremental",
        mcp_servers=_servers("t2"),
        timeout=20,
        allow_web=False,
    )
    assert failed.ok is False
    assert failed.error_code == "permission_gate_unavailable"
    assert failed.prompt_started is False
    # N-3：被丢弃的新会话不得上报
    assert failed.session_created is False
    assert failed.session_id == ""
    assert failed.active_session_id == ""
    assert "fail-closed" in failed.stderr
    # 重试（仍按原 session_id=A）：第三次 session/new 补回 default，能通过闸并成功
    retry = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="third",
        cwd=tmp_path,
        resume_session_id=a_id,
        resume_prompt="incremental",
        mcp_servers=_servers("t3"),
        timeout=20,
        allow_web=False,
    )
    assert retry.ok, retry.stderr
    assert retry.error_code == ""
    assert retry.session_reused is False
    assert retry.session_created is True
    assert retry.session_id == "sess-native-no_resume_gate_retry-3"
    assert retry.permission_mode == "default"
    evs = _events(_log_path(command))
    news = [e for e in evs if e["event"] == "method" and e["method"] == "session/new"]
    assert len(news) == 3
    closes = [
        e["params"]["sessionId"]
        for e in evs
        if e["event"] == "method" and e["method"] == "session/close"
    ]
    assert "sess-native-no_resume_gate_retry-2" in closes
    prompts = [e for e in evs if e["event"] == "method" and e["method"] == "session/prompt"]
    assert len(prompts) == 2  # 第三轮成功发出 prompt


async def test_native_runtime_adapter_exit_before_prompt_does_not_report_created_session(
    tmp_path: Path,
) -> None:
    """建会话后 adapter 进程退出：会话号随进程没掉，不得再上报本轮创建/活跃会话（P2-2）。"""
    command = _write_adapter(tmp_path, "exit_after_new")
    result = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="hi",
        cwd=tmp_path,
        mcp_servers=_servers("t1"),
        timeout=20,
        allow_web=True,
    )
    assert result.ok is False
    assert result.error_code == "crash"
    assert result.prompt_started is False
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""
    methods = [e["method"] for e in _events(_log_path(command)) if e["event"] == "method"]
    assert "session/new" in methods
    assert "session/prompt" not in methods


async def test_native_runtime_handshake_timeout_before_prompt_does_not_report_created_session(
    tmp_path: Path,
) -> None:
    """`session/set_mode` 握手超时并 abort 进程：同样不得上报本轮新建的会话（P2-2）。"""
    command = _write_adapter(tmp_path, "set_mode_hangs")
    result = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="hi",
        cwd=tmp_path,
        mcp_servers=_servers("t1"),
        timeout=2,
        allow_web=True,
    )
    assert result.ok is False
    assert result.timed_out is True
    assert result.stop_reason == "timeout"
    assert result.prompt_started is False
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""
    methods = [e["method"] for e in _events(_log_path(command)) if e["event"] == "method"]
    assert "session/new" in methods
    assert "session/prompt" not in methods


async def test_native_runtime_prompt_exit_does_not_report_created_session(
    tmp_path: Path,
) -> None:
    """prompt 已发出后 adapter 进程退出：进程死了会话号同样失效，不再上报（R5-5）。"""
    command = _write_adapter(tmp_path, "prompt_exit")
    result = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="hi",
        cwd=tmp_path,
        mcp_servers=_servers("pe"),
        timeout=20,
        allow_web=True,
    )
    assert result.ok is False
    assert result.error_code == "crash"
    assert result.prompt_started is True
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""


async def test_native_runtime_prompt_timeout_does_not_report_created_session(
    tmp_path: Path,
) -> None:
    """prompt 阶段硬超时（abort 进程）：本轮新建会话已死，不再上报（R5-5）。"""
    command = _write_adapter(tmp_path, "claude_full")
    result = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="slow turn",
        cwd=tmp_path,
        mcp_servers=_servers("pt"),
        timeout=2,
        allow_web=True,
    )
    assert result.ok is False
    assert result.timed_out is True
    assert result.stop_reason == "timeout"
    assert result.prompt_started is True
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""


async def test_native_runtime_soft_wrapup_failure_abort_does_not_report_created_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """软超时收尾失败（adapter 不理 cancel）回落硬杀：本轮新建会话随进程失效，不再上报（P3-6）。"""
    from app.agent.listener.acp import native_runtime as native_runtime_module

    monkeypatch.setattr(native_runtime_module, "SOFT_WRAPUP_GRACE_SECONDS", 0.3)
    command = _write_adapter(tmp_path, "ignore_cancel")
    result = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="非对话长任务",
        cwd=tmp_path,
        mcp_servers=_servers("sw"),
        timeout=20,
        soft_timeout=0.2,
        allow_web=True,
    )
    assert result.ok is False
    assert result.soft_timed_out is True
    assert result.soft_wrapup_failed is True
    assert result.timed_out is True
    assert result.cancelled is False
    assert result.error_code == ""
    assert result.prompt_started is True
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""
    assert native_runtime_count() == 0


async def test_native_runtime_token_cutoff_abort_does_not_report_created_session(
    tmp_path: Path,
) -> None:
    """流式用量超 token_limit 截断并 abort 进程：本轮新建会话随之失效，不再上报（同 P3-6 口径）。"""
    command = _write_adapter(tmp_path, "cutoff_usage")
    result = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="hi",
        cwd=tmp_path,
        mcp_servers=_servers("co"),
        timeout=20,
        token_limit=100,
        allow_web=True,
    )
    assert result.ok is False
    assert result.token_cutoff is True
    assert result.prompt_started is True
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""
    assert native_runtime_count() == 0


async def test_native_runtime_non_protocol_error_discards_created_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """建会话后的非协议异常（OSError/ValueError）：清理本轮会话，也不发 prompt（R4-4）。"""
    original_request = _NativeConnection.request

    async def broken_writer(self: _NativeConnection, method: str, params: Any) -> dict[str, Any]:
        if method == "session/set_mode":
            raise ValueError("假异常：非协议层失败")
        return await original_request(self, method, params)

    monkeypatch.setattr(_NativeConnection, "request", broken_writer)
    command = _write_adapter(tmp_path, "claude_full")
    result = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="hi",
        cwd=tmp_path,
        mcp_servers=_servers("t1"),
        timeout=20,
        allow_web=True,
    )
    assert result.ok is False
    assert result.error_code == "protocol"
    assert result.prompt_started is False
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""
    methods = [e["method"] for e in _events(_log_path(command)) if e["event"] == "method"]
    # 进程还活着，必须显式回收本轮新建的会话，不能只丢内存记录
    assert "session/close" in methods
    assert "session/prompt" not in methods


async def test_native_runtime_gate_fail_without_close_capability_cancels_only(
    tmp_path: Path,
) -> None:
    """adapter 未广告 `session/close`：失败轮只发 `session/cancel`，且下一轮不复用该会话（R4-3）。"""
    command = _write_adapter(tmp_path, "no_close_auto_only")
    failed = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="restricted",
        cwd=tmp_path,
        mcp_servers=_servers("t1"),
        timeout=20,
        allow_web=False,
    )
    assert failed.ok is False
    assert failed.error_code == "permission_gate_unavailable"
    assert failed.session_created is False
    assert failed.session_id == ""
    assert failed.active_session_id == ""
    methods: list[str] = []
    # `session/cancel` 是通知（不等回包），子进程落日志有先后：给它一点时间到位
    for _ in range(40):
        methods = [e["method"] for e in _events(_log_path(command)) if e["event"] == "method"]
        if "session/cancel" in methods:
            break
        await asyncio.sleep(0.05)
    assert "session/cancel" in methods
    assert "session/close" not in methods
    assert "session/prompt" not in methods
    # 下一轮：同一常驻进程另建新会话，不复用失败轮那个
    nxt = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="next",
        cwd=tmp_path,
        mcp_servers=_servers("t2"),
        timeout=20,
        allow_web=True,
    )
    assert nxt.ok, nxt.stderr
    assert nxt.session_reused is False
    assert nxt.session_created is True
    assert nxt.session_id == "sess-native-no_close_auto_only"
    evs = _events(_log_path(command))
    spawns = [e for e in evs if e["event"] == "spawn"]
    assert len(spawns) == 1
    news = [e for e in evs if e["event"] == "method" and e["method"] == "session/new"]
    assert len(news) == 2


async def test_native_runtime_no_close_discard_recycles_process_at_threshold(
    tmp_path: Path,
) -> None:
    """无 `session/close` 能力：丢弃达阈值后回收常驻 adapter，不让会话无界积累（P2 第六轮）。"""
    command = _write_adapter(tmp_path, "no_close_auto_only")
    log = _log_path(command)
    for turn in range(2):
        failed = await run_native_acp_streaming(
            cli="claude",
            command=command,
            prompt=f"restricted-{turn}",
            cwd=tmp_path,
            mcp_servers=_servers(f"r{turn}"),
            timeout=20,
            allow_web=False,
        )
        assert failed.ok is False
        assert failed.error_code == "permission_gate_unavailable"
        assert failed.session_created is False
        assert failed.session_id == ""
        assert failed.active_session_id == ""
        # 前两次丢弃都还没到阈值：同一个常驻进程继续用，不回收
        evs = _events(log)
        assert len([e for e in evs if e["event"] == "spawn"]) == 1
        assert native_runtime_count() == 1
    third = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="restricted-2",
        cwd=tmp_path,
        mcp_servers=_servers("r2"),
        timeout=20,
        allow_web=False,
    )
    assert third.ok is False
    assert third.error_code == "permission_gate_unavailable"
    assert third.session_created is False
    assert third.session_id == ""
    assert third.active_session_id == ""
    # 第 3 次丢弃到阈值：回收常驻 adapter（连接已 dead 并被移出注册表）
    assert native_runtime_count() == 0
    evs = _events(log)
    assert len([e for e in evs if e["event"] == "spawn"]) == 1
    assert len([e for e in evs if e["event"] == "method" and e["method"] == "session/new"]) == 3
    # 下一轮走新进程（冷启动），会话从新进程重新建
    nxt = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="next",
        cwd=tmp_path,
        mcp_servers=_servers("r3"),
        timeout=20,
        allow_web=True,
    )
    assert nxt.ok, nxt.stderr
    assert nxt.session_reused is False
    assert nxt.session_created is True
    evs = _events(log)
    assert len([e for e in evs if e["event"] == "spawn"]) == 2
    assert len([e for e in evs if e["event"] == "method" and e["method"] == "session/new"]) == 4


async def test_native_runtime_close_capable_gate_failures_do_not_recycle_process(
    tmp_path: Path,
) -> None:
    """有 `session/close` 能力：闸失败真正关闭会话，不计数、不回收常驻进程（P2 对照）。"""
    command = _write_adapter(tmp_path, "full_only")
    log = _log_path(command)
    for turn in range(4):
        failed = await run_native_acp_streaming(
            cli="claude",
            command=command,
            prompt=f"restricted-{turn}",
            cwd=tmp_path,
            mcp_servers=_servers(f"c{turn}"),
            timeout=20,
            allow_web=False,
        )
        assert failed.ok is False
        assert failed.error_code == "permission_gate_unavailable"
        assert native_runtime_count() == 1
    evs = _events(log)
    assert len([e for e in evs if e["event"] == "spawn"]) == 1
    closes = [e for e in evs if e["event"] == "method" and e["method"] == "session/close"]
    assert len(closes) == 4


async def test_native_runtime_close_failure_counts_toward_recycle(
    tmp_path: Path,
) -> None:
    """广告了 `session/close` 但 close 失败：未确认清理且连接还活着，同样计入阈值并回收（R6 P3-1）。"""
    command = _write_adapter(tmp_path, "close_error_auto_only")
    log = _log_path(command)
    for turn in range(2):
        failed = await run_native_acp_streaming(
            cli="claude",
            command=command,
            prompt=f"restricted-{turn}",
            cwd=tmp_path,
            mcp_servers=_servers(f"ce{turn}"),
            timeout=20,
            allow_web=False,
        )
        assert failed.ok is False
        assert failed.error_code == "permission_gate_unavailable"
        assert failed.session_created is False
        assert failed.session_id == ""
        assert failed.active_session_id == ""
        # 前两次 close 失败还没到阈值：同一个常驻进程继续用，不回收
        evs = _events(log)
        assert len([e for e in evs if e["event"] == "spawn"]) == 1
        assert native_runtime_count() == 1
    third = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="restricted-2",
        cwd=tmp_path,
        mcp_servers=_servers("ce2"),
        timeout=20,
        allow_web=False,
    )
    assert third.ok is False
    assert third.error_code == "permission_gate_unavailable"
    assert third.session_created is False
    assert third.session_id == ""
    assert third.active_session_id == ""
    # 第 3 次 close 失败到阈值：清理未被确认，回收常驻 adapter（连接已 dead 并移出注册表）
    assert native_runtime_count() == 0
    evs = _events(log)
    assert len([e for e in evs if e["event"] == "spawn"]) == 1
    closes = [e for e in evs if e["event"] == "method" and e["method"] == "session/close"]
    assert len(closes) == 3
    # 下一轮走新进程（冷启动），会话从新进程重新建
    nxt = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="next",
        cwd=tmp_path,
        mcp_servers=_servers("ce3"),
        timeout=20,
        allow_web=True,
    )
    assert nxt.ok, nxt.stderr
    assert nxt.session_reused is False
    assert nxt.session_created is True
    evs = _events(log)
    assert len([e for e in evs if e["event"] == "spawn"]) == 2
    assert len([e for e in evs if e["event"] == "method" and e["method"] == "session/new"]) == 4


async def test_native_runtime_cancelled_cleanup_counts_toward_recycle(
    tmp_path: Path,
) -> None:
    """清理 RPC 期间任务被取消（CancelledError）：未确认清理同样计入阈值，第 3 次后回收（R7 P2）。"""
    command = _write_adapter(tmp_path, "close_hang_auto_only")
    log = _log_path(command)

    async def wait_close_events(expected: int) -> None:
        for _ in range(200):
            closes = [
                e
                for e in _events(log)
                if e["event"] == "method" and e["method"] == "session/close"
            ]
            if len(closes) >= expected:
                return
            await asyncio.sleep(0.05)
        pytest.fail(f"等待第 {expected} 次 session/close 出现超时")

    async def cancelled_turn(turn: int, close_seq: int) -> None:
        task = asyncio.create_task(
            run_native_acp_streaming(
                cli="claude",
                command=command,
                prompt=f"restricted-{turn}",
                cwd=tmp_path,
                mcp_servers=_servers(f"cc{turn}"),
                timeout=20,
                allow_web=False,
            )
        )
        await wait_close_events(close_seq)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    for turn in range(2):
        await cancelled_turn(turn, turn + 1)
        # 前两次取消还没到阈值：同一个常驻进程继续用，不回收
        evs = _events(log)
        assert len([e for e in evs if e["event"] == "spawn"]) == 1
        assert native_runtime_count() == 1
    # 第 3 次取消到阈值：清理未确认，回收常驻 adapter（连接已 dead 并移出注册表）
    await cancelled_turn(2, 3)
    assert native_runtime_count() == 0
    evs = _events(log)
    assert len([e for e in evs if e["event"] == "spawn"]) == 1
    closes = [e for e in evs if e["event"] == "method" and e["method"] == "session/close"]
    assert len(closes) == 3
    # 下一轮走新进程（冷启动），会话从新进程重新建
    nxt = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="next",
        cwd=tmp_path,
        mcp_servers=_servers("cc3"),
        timeout=20,
        allow_web=True,
    )
    assert nxt.ok, nxt.stderr
    assert nxt.session_reused is False
    assert nxt.session_created is True
    evs = _events(log)
    assert len([e for e in evs if e["event"] == "spawn"]) == 2
    assert len([e for e in evs if e["event"] == "method" and e["method"] == "session/new"]) == 4


async def test_native_runtime_cancel_streams_and_connection_stays_reusable(
    tmp_path: Path,
) -> None:
    command = _write_adapter(tmp_path, "claude_full")
    cancelled = False

    async def cancel_check() -> bool:
        nonlocal cancelled
        if cancelled:
            return True
        await asyncio.sleep(0.5)
        cancelled = True
        return True

    texts: list[str] = []
    result = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="slow turn",
        cwd=tmp_path,
        timeout=15,
        cancel_check=cancel_check,
        on_text=lambda t: _collect(texts, t),
    )
    assert result.cancelled is True
    assert result.stop_reason == "cancelled"
    assert result.timed_out is False
    assert "cancelled-marker" in "".join(texts)
    evs = _events(_log_path(command))
    assert any(e["event"] == "method" and e["method"] == "session/cancel" for e in evs)
    # 优雅取消后常驻连接仍可复用，无需重启进程
    followup = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="after cancel",
        cwd=tmp_path,
        timeout=20,
    )
    assert followup.ok, followup.stderr
    spawns = [e for e in _events(_log_path(command)) if e["event"] == "spawn"]
    assert len(spawns) == 1


async def test_native_runtime_permission_no_allow_option_cancels(
    tmp_path: Path,
) -> None:
    """没有明确 allow 选项时（如只有 reject）权限结果 cancelled，不发明授权。"""
    command = _write_adapter(tmp_path, "claude_full")
    log = _log_path(command)
    result = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="noallow turn",
        cwd=tmp_path,
        timeout=20,
    )
    assert result.stop_reason == "cancelled"
    evs = _events(log)
    responses = [e for e in evs if e["event"] == "response" and e["id"] == 9001]
    assert responses
    assert responses[0]["result"]["outcome"] == {"outcome": "cancelled"}


async def test_native_runtime_restricted_mode_only_selects_allow_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Claude default 等受限模式即使广告 allow_always 也只选 allow_once，并审计 policy。"""
    command = _write_adapter(tmp_path, "claude_full")
    log = _log_path(command)
    texts: list[str] = []
    with caplog.at_level("INFO"):
        result = await run_native_acp_streaming(
            cli="claude",
            command=command,
            prompt="restricted turn",
            cwd=tmp_path,
            timeout=20,
            permission_mode="default",
            permission_mode_default=False,
            on_text=lambda t: _collect(texts, t),
        )
    assert result.ok, result.stderr
    assert result.permission_mode == "default"
    assert result.permission_mode_status == "in_effect"
    assert "permission=opt-once" in "".join(texts)
    assert "permission=opt-always" not in "".join(texts)
    evs = _events(log)
    set_modes = [e for e in evs if e["event"] == "method" and e["method"] == "session/set_mode"]
    assert [e["params"]["modeId"] for e in set_modes] == ["default"]
    responses = [e for e in evs if e["event"] == "response" and e["id"] == 9001]
    assert responses[0]["result"]["outcome"] == {
        "outcome": "selected",
        "optionId": "opt-once",
    }
    assert "mode=default policy=mode_restricted tool=" in caplog.text
    assert "outcome=selected option=opt-once" in caplog.text


def test_runtime_key_ignores_per_wake_session_and_access_but_isolates_identity(
    tmp_path: Path,
) -> None:
    from app.agent.listener.acp.native_runtime import _runtime_key

    base_env = {
        "ARENA_BASE_URL": "http://127.0.0.1:8700",
        "ARENA_API_KEY": "k-1",
        "ARENA_AGENT_ID": "agent-1",
        "ARENA_SESSION": "wake:1",
        "ARENA_ACCESS": "full",
        "HOME": str(tmp_path / "home"),
        "USERPROFILE": str(tmp_path / "home"),
        "PATH": "/usr/bin",
        "CLAUDE_CONFIG_DIR": str(tmp_path / "claude-config"),
    }
    argv = (sys.executable, "fake.py")
    cwd = tmp_path / "agent"
    first = _runtime_key(cli="claude", argv=argv, cwd=cwd, env=base_env)
    assert first == _runtime_key(
        cli="claude",
        argv=argv,
        cwd=cwd,
        env={**base_env, "ARENA_SESSION": "wake:2", "ARENA_ACCESS": "held"},
    )
    # 真实 profile/auth/config identity 改变必须隔离出不同 key。
    assert first != _runtime_key(
        cli="claude", argv=argv, cwd=cwd, env={**base_env, "ARENA_AGENT_ID": "agent-2"}
    )
    assert first != _runtime_key(
        cli="claude", argv=argv, cwd=cwd, env={**base_env, "ARENA_API_KEY": "k-2"}
    )
    assert first != _runtime_key(
        cli="claude", argv=argv, cwd=cwd, env={**base_env, "ARENA_BASE_URL": "https://x"}
    )
    assert first != _runtime_key(
        cli="claude", argv=argv, cwd=cwd, env={**base_env, "CLAUDE_CONFIG_DIR": str(tmp_path / "other")}
    )
    assert first != _runtime_key(
        cli="claude", argv=argv, cwd=cwd, env={**base_env, "HOME": str(tmp_path / "home2")}
    )
    assert first != _runtime_key(cli="codex", argv=argv, cwd=cwd, env=base_env)
    assert first != _runtime_key(
        cli="claude", argv=(sys.executable, "other.py"), cwd=cwd, env=base_env
    )
    assert first != _runtime_key(
        cli="claude", argv=argv, cwd=tmp_path / "agent2", env=base_env
    )


async def test_native_runtime_reuses_process_across_wake_sessions_and_prunes_idle(
    tmp_path: Path,
) -> None:
    import time

    from app.agent.listener.acp.native_runtime import (
        _RUNTIMES,
        NATIVE_IDLE_TTL_SECONDS,
        _prune_runtimes,
    )
    command = _write_adapter(tmp_path, "claude_full")
    log = _log_path(command)
    base_env = {
        "ARENA_BASE_URL": "http://127.0.0.1:8700",
        "ARENA_API_KEY": "k-1",
        "ARENA_AGENT_ID": "agent-1",
        "HOME": str(tmp_path / "home"),
        "USERPROFILE": str(tmp_path / "home"),
        "PATH": "/usr/bin",
    }
    first = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="wake one",
        cwd=tmp_path,
        timeout=20,
        env={**base_env, "ARENA_SESSION": "wake:1", "ARENA_ACCESS": "full"},
    )
    second = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="wake two",
        cwd=tmp_path,
        timeout=20,
        env={**base_env, "ARENA_SESSION": "wake:2", "ARENA_ACCESS": "held"},
    )
    assert first.ok, first.stderr
    assert second.ok, second.stderr
    spawns = [e for e in _events(log) if e["event"] == "spawn"]
    assert len(spawns) == 1
    assert native_runtime_count() == 1
    # 不同 Agent 身份必须另起一个常驻进程，不能复用 agent-1 的认证进程。
    other = await run_native_acp_streaming(
        cli="claude",
        command=command,
        prompt="agent two",
        cwd=tmp_path,
        timeout=20,
        env={**base_env, "ARENA_AGENT_ID": "agent-2", "ARENA_SESSION": "wake:3"},
    )
    assert other.ok, other.stderr
    assert len([e for e in _events(log) if e["event"] == "spawn"]) == 2
    assert native_runtime_count() == 2
    # 空闲 TTL 过期后 prune 关闭进程并清理登记。
    stale_connections = list(_RUNTIMES.values())
    for connection in stale_connections:
        connection.last_used = time.monotonic() - NATIVE_IDLE_TTL_SECONDS - 1.0
    _prune_runtimes(time.monotonic())
    assert native_runtime_count() == 0
    assert not _RUNTIMES
    for _ in range(160):
        if all(
            connection.dead
            and (connection.process is None or connection.process.returncode is not None)
            for connection in stale_connections
        ):
            break
        await asyncio.sleep(0.05)
    assert all(
        connection.dead
        and (connection.process is None or connection.process.returncode is not None)
        for connection in stale_connections
    )
    assert any(e["event"] == "eof" for e in _events(log))


async def test_selected_native_transport_runs_native_runtime_and_ignores_legacy_runner(
    tmp_path: Path,
) -> None:
    """select_transport(native) 即使收到 legacy acp_runner，也必须走常驻 native runtime。"""
    from app.agent.listener.runner import PRESETS
    from app.agent.listener.transport import AcpTransport, TurnRequest, select_transport

    command = _write_adapter(tmp_path, "claude_full")
    log = _log_path(command)
    legacy_calls: list[dict[str, Any]] = []

    async def legacy_runner(**kwargs: Any) -> RunResult:
        legacy_calls.append(kwargs)
        raise AssertionError("native profile 不得调用 legacy acp runner")

    detect = lambda *args, **kwargs: {
        "available": True,
        "path": str(command[1]),
        "reason": "",
        "source": "PATH",
    }
    selected = select_transport(
        "claude",
        PRESETS["claude"],
        configured="native",
        acp_runner=legacy_runner,
        detect=detect,
    )
    assert isinstance(selected.transport, AcpTransport)
    assert selected.transport.profile.is_native
    assert getattr(selected.transport._runner, "__name__", "") == "run_native_acp_streaming"

    # 直接构造同样不能由 runner 参数覆盖 native profile。
    direct = AcpTransport(
        cli="claude", command=command, runner=legacy_runner, profile=selected.transport.profile
    )
    assert getattr(direct._runner, "__name__", "") == "run_native_acp_streaming"

    # 真实 dispatch：经选中 transport.run() 跑两轮不同 wake session，只起一个 fake adapter。
    selected.transport._command = command
    events: list[Any] = []

    async def sink(event: Any) -> None:
        events.append(event)

    async def no_cancel() -> bool:
        return False

    base_env = {
        "ARENA_BASE_URL": "http://127.0.0.1:8700",
        "ARENA_API_KEY": "k-1",
        "ARENA_AGENT_ID": "agent-native",
        "HOME": str(tmp_path / "home"),
        "USERPROFILE": str(tmp_path / "home"),
        "PATH": "/usr/bin",
    }
    first = await selected.transport.run(
        TurnRequest(
            prompt="hello native",
            full_prompt="hello native",
            cwd=tmp_path,
            env={**base_env, "ARENA_SESSION": "wake:1", "ARENA_ACCESS": "full"},
            timeout=20,
            session_id="wake:1",
            allow_web=True,
        ),
        sink,
        cancel_check=no_cancel,
    )
    second = await selected.transport.run(
        TurnRequest(
            prompt="hello again",
            full_prompt="hello again",
            cwd=tmp_path,
            env={**base_env, "ARENA_SESSION": "wake:2", "ARENA_ACCESS": "held"},
            timeout=20,
            session_id="wake:2",
            allow_web=True,
        ),
        sink,
        cancel_check=no_cancel,
    )
    assert first.ok, first.stderr
    assert second.ok, second.stderr
    assert not legacy_calls
    assert native_runtime_count() == 1
    assert len([e for e in _events(log) if e["event"] == "spawn"]) == 1
    assert any(e.kind == "text" and "permission=opt-always" in e.payload.get("text", "") for e in events)
    await close_native_acp_runtimes()
    assert native_runtime_count() == 0


async def test_native_runtime_notifications_refresh_config_option_and_keep_mode_gating(
    tmp_path: Path,
) -> None:
    """常驻连接收到 config_option_update/current_mode_update/未知通知：观测落回并隔离复用。"""
    command = _write_adapter(tmp_path, "notify", cli="dsh")
    first = await run_native_acp_streaming(
        cli="dsh",
        command=command,
        prompt="hi",
        cwd=tmp_path,
        timeout=20,
    )
    assert first.ok, first.stderr
    assert first.prompt_started is True
    assert first.config_options_observed is True
    by_id = {item["id"]: item for item in first.config_options}
    assert by_id["model"]["currentValue"] == "m2"
    # current_mode_update 只记录，不改本轮 active_permission_mode。
    assert first.permission_mode == "default"
    assert first.available_permission_modes == ["default", "plan"]

    # 同会话复用下一轮：仍读到通知后的 configOptions，说明状态写回了常驻 session。
    second = await run_native_acp_streaming(
        cli="dsh",
        command=command,
        prompt="again",
        cwd=tmp_path,
        resume_session_id=first.session_id,
        timeout=20,
    )
    assert second.ok, second.stderr
    assert second.session_reused is True
    assert second.config_options_observed is True
    by_id2 = {item["id"]: item for item in second.config_options}
    assert by_id2["model"]["currentValue"] == "m2"
    assert second.permission_mode == "default"
    methods = [e["method"] for e in _events(_log_path(command)) if e["event"] == "method"]
    assert methods.count("session/new") == 1
    assert methods.count("session/prompt") == 2
    assert "session/set_mode" not in methods


async def test_native_runtime_stale_model_override_fails_closed_before_prompt(
    tmp_path: Path,
) -> None:
    command = _write_adapter(tmp_path, "notify", cli="dsh")
    result = await run_native_acp_streaming(
        cli="dsh",
        command=command,
        prompt="hi",
        cwd=tmp_path,
        timeout=20,
        config_values={"model": "removed"},
    )
    assert result.ok is False
    assert result.error_code == "model_override_invalid"
    assert result.prompt_started is False
    assert "当前模型覆盖已失效，请在模型选择器重选或恢复跟随本地默认" in result.stderr
    methods = [e["method"] for e in _events(_log_path(command)) if e["event"] == "method"]
    assert "session/set_config_option" not in methods
    assert "session/prompt" not in methods
