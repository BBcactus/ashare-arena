"""ACP 传输层的纯单测：不依赖真 adapter，喂构造/录制的 `session/update` 序列。

端到端（真 adapter）走 `scripts/acp_smoke.py` 手工冒烟，不放这里（CI 没有 adapter）。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from app.agent.domain.local_tools import LOCAL_TOOLS_DISABLED_HINT
from app.agent.listener import acp
from app.agent.listener.acp import (
    AcpAdapterNotFound,
    AcpMapper,
    PermissionGateUnavailable,
    classify_error,
    detect_adapter,
    gated_permission_request,
    local_tools_policy,
    permission_outcome,
    redact_secrets,
    resolve_adapter_command,
    resolve_transport,
    restricted_permission_mode,
    run_acp_streaming,
    tool_allowed,
)
from app.agent.listener.acp.native_runtime import (
    close_native_acp_runtimes,
    run_native_acp_streaming,
)
from app.agent.listener.acp.transport import (
    GATE_COMPATIBLE_PERMISSION_MODES,
    _gate_restriction_kinds,
)
from app.agent.listener.runner import CHAT_DISALLOWED_TOOLS
from app.agent.listener.turn import TurnWriter
from app.agent.listener.usage import TokenUsage

# ---------------------------------------------------------------- 选择与解析

_NO_HOME = Path("/nonexistent/arena-runs/acp")


def test_transport_defaults_to_auto(monkeypatch) -> None:
    """默认 auto：不配置也能跑，探测交给 detect_adapter（探测不到就降级 cli）。"""
    from app.agent.listener.acp import detect

    monkeypatch.setattr(detect, "ACP_HOME_DIR", _NO_HOME)
    assert resolve_transport("claude", env={}) == "auto"
    assert resolve_transport("echo", env={}) == "auto"


def test_transport_explicit_config_wins_over_env() -> None:
    assert resolve_transport("claude", configured="acp", env={}) == "acp"
    assert resolve_transport("claude", configured="cli", env={}) == "cli"
    # 显式配了 cli 就压过环境变量（便于临时排查）
    assert (
        resolve_transport("claude", configured="cli", env={"ARENA_AGENT_TRANSPORT": "acp"})
        == "cli"
    )
    assert resolve_transport("claude", env={"ARENA_AGENT_TRANSPORT": "ACP "}) == "acp"
    assert resolve_transport("claude", env={"ARENA_AGENT_TRANSPORT": "auto"}) == "auto"


def test_transport_rejects_unknown_value_and_unsupported_cli() -> None:
    with pytest.raises(ValueError, match="未知 transport"):
        resolve_transport("claude", configured="socket", env={})
    with pytest.raises(ValueError, match="只支持 claude, codex"):
        resolve_transport("echo", configured="acp", env={})


def _patch_lookup(monkeypatch, *, which, home=_NO_HOME) -> None:
    from app.agent.listener.acp import detect

    # 真 `shutil.which` 对绝对路径只查存在性；探测代码依赖这点来「指了路径就不往下找」
    def lookup(name: str) -> str | None:
        return None if Path(name).is_absolute() else which(name)

    monkeypatch.setattr(detect.shutil, "which", lookup)
    monkeypatch.setattr(detect, "ACP_HOME_DIR", home)


def test_detect_order_configured_env_path_home(tmp_path: Path, monkeypatch) -> None:
    exe = tmp_path / "claude-agent-acp.exe"
    exe.write_text("", encoding="utf-8")
    home = tmp_path / "home"
    (home / "node_modules" / ".bin").mkdir(parents=True)
    # `node_modules/.bin` 里 npm 用同一个名字放了两份：Windows 上是 `.cmd` 垫片 + 无扩展名的
    # sh 脚本（必须挑 .cmd，否则 `create_subprocess_exec` 直接 [WinError 193]）；Linux/macOS
    # 上只有无扩展名那一份。期望值因此按平台算，别把 Windows 的后缀写死进断言。
    bin_dir = home / "node_modules" / ".bin"
    plain = bin_dir / "claude-agent-acp"
    home_exe = Path(f"{plain}.cmd") if os.name == "nt" else plain
    home_exe.write_text("", encoding="utf-8")
    if os.name == "nt":
        plain.write_text("", encoding="utf-8")

    # 显式配置 > 环境变量 > PATH > 约定目录
    _patch_lookup(monkeypatch, which=lambda name: "/fake/bin/" + name, home=home)
    assert detect_adapter("claude", configured=str(exe), env={})["path"] == str(exe)
    assert (
        detect_adapter("claude", env={"ARENA_ACP_CLAUDE": str(exe)})["path"] == str(exe)
    )
    assert detect_adapter("claude", env={})["path"] == "/fake/bin/claude-agent-acp"
    # PATH 没有 → 约定目录（npm 局部安装的位置）
    _patch_lookup(monkeypatch, which=lambda name: None, home=home)
    found = detect_adapter("claude", env={})
    assert found["available"] is True
    assert found["path"] == str(home_exe)
    assert found["source"] == "home"


def test_detect_missing_is_not_available_and_reason_is_readable(tmp_path: Path, monkeypatch) -> None:
    """auto 模式下靠这个 reason 给人看：必须说明查过哪儿、该怎么办。"""
    _patch_lookup(monkeypatch, which=lambda name: None)
    missing = detect_adapter("claude", env={})
    assert missing["available"] is False
    assert missing["path"] == ""
    assert "claude-agent-acp" in missing["reason"]
    assert "ARENA_ACP_CLAUDE" in missing["reason"]
    # 指了路径却不存在 → 就地失败，不再往 PATH 找（否则更难排查）
    _patch_lookup(monkeypatch, which=lambda name: "/fake/bin/" + name)
    broken = detect_adapter("claude", configured=str(tmp_path / "nope.exe"), env={})
    assert broken["available"] is False
    assert "不存在或不可执行" in broken["reason"]
    # 没有对应 adapter 的 cli
    assert detect_adapter("echo", env={})["available"] is False


def test_resolve_adapter_command_fail_fast(tmp_path: Path, monkeypatch) -> None:
    _patch_lookup(monkeypatch, which=lambda name: None)
    with pytest.raises(AcpAdapterNotFound, match="找不到 ACP adapter claude-agent-acp"):
        resolve_adapter_command("claude", env={})
    with pytest.raises(AcpAdapterNotFound, match="没有对应的 ACP adapter"):
        resolve_adapter_command("echo", env={})


def test_detect_probes_version_only_when_asked(monkeypatch) -> None:
    _patch_lookup(monkeypatch, which=lambda name: None)
    plain = detect_adapter("claude", configured=sys.executable, env={})
    assert plain["available"] is True
    assert plain["version"] == ""
    probed = detect_adapter("claude", configured=sys.executable, env={}, probe_version=True)
    assert probed["version"].startswith("Python")


def test_redact_secrets_masks_keys() -> None:
    raw = "Authorization: Bearer sk-abcdef123456 api_key=secretsecret123"
    masked = redact_secrets(raw)
    assert "sk-abcdef123456" not in masked
    assert "secretsecret123" not in masked
    assert "***" in masked


def test_spawn_argv_wraps_windows_cmd_shims() -> None:
    """npm 装出来的 .cmd 必须经 cmd /c 才能起；普通可执行文件原样传。"""
    import os

    from app.agent.listener.acp import transport as transport_mod

    shim = "C:/tools/claude-agent-acp.cmd"
    wrapped = transport_mod.spawn_argv(shim)
    plain = transport_mod.spawn_argv(["node", "adapter.js"])
    if os.name == "nt":
        assert wrapped == ("cmd", "/c", shim)
    else:
        assert wrapped == (shim,)
    assert plain == ("node", "adapter.js")


# ---------------------------------------------------------------- 权限策略


def _call(name: str, kind: str = "other") -> dict:
    return {"toolCallId": "c1", "title": name, "kind": kind, "rawInput": {}}


def _options(*kinds: str) -> list[dict]:
    return [
        {"optionId": f"opt-{kind}", "kind": kind, "name": kind} for kind in kinds
    ]


def test_permission_allows_mcp_tool_once() -> None:
    params = {
        "toolCall": _call("mcp__ashare-arena__quote_get"),
        "options": _options("reject_once", "allow_once"),
    }
    assert permission_outcome(
        params, cli="claude", permission_mode="bypassPermissions"
    ) == {"outcome": {"outcome": "selected", "optionId": "opt-allow_once"}}


def test_permission_allows_builtin_tools_by_default() -> None:
    """item 242：本地工具默认全放行——文件 / 命令不再按 kind 拒。

    出网（S3）是唯一的例外：`WebFetch`/`WebSearch` 默认关，见
    `tests/test_web_gate.py`，这里只钉「本地工具不受它影响」。
    """
    for name, kind in (
        ("Bash", "execute"),
        ("Read", "read"),
        ("Write", "edit"),
        ("Edit", "edit"),
        ("Glob", "search"),
        ("Delete", "delete"),
    ):
        params = {"toolCall": _call(name, kind), "options": _options("reject_once", "allow_once")}
        assert permission_outcome(
            params, cli="claude", permission_mode="bypassPermissions"
        ) == {"outcome": {"outcome": "selected", "optionId": "opt-allow_once"}}, name


def test_permission_locked_policy_denies_local_tools() -> None:
    """配置中心关掉 `agent.local_tools_allowed` 时回到旧的「全禁」。"""
    disallowed, deny_kinds = local_tools_policy(False)
    assert "Bash" in disallowed
    assert "execute" in deny_kinds
    for name, kind in (("Bash", "execute"), ("Read", "read"), ("Write", "edit")):
        params = {"toolCall": _call(name, kind), "options": _options("allow_once", "reject_once")}
        assert permission_outcome(
            params, disallowed=disallowed, deny_kinds=deny_kinds
        ) == {"outcome": {"outcome": "selected", "optionId": "opt-reject_once"}}, name
    # MCP 工具不受总闸影响（它是平台自己的工具，不是本机能力）
    params = {
        "toolCall": _call("mcp__ashare-arena__order_place"),
        "options": _options("reject_once", "allow_once"),
    }
    assert permission_outcome(
        params,
        cli="claude",
        permission_mode="bypassPermissions",
        disallowed=disallowed,
        deny_kinds=deny_kinds,
    ) == {"outcome": {"outcome": "selected", "optionId": "opt-allow_once"}}


def test_permission_matches_cli_disallowed_list_when_locked() -> None:
    assert "Bash" in CHAT_DISALLOWED_TOOLS
    disallowed, deny_kinds = local_tools_policy(False)
    assert not tool_allowed(
        _call("Bash", "execute"), disallowed=disallowed, deny_kinds=deny_kinds
    )
    assert not tool_allowed(
        {"toolCallId": "c", "title": "Bash: 跑个命令", "kind": "other"},
        disallowed=disallowed,
        deny_kinds=deny_kinds,
    )
    # 与 `--disallowedTools` 同一批：TodoWrite 这类也只当工具名比对
    assert not tool_allowed(
        _call("TodoWrite", "other"), disallowed=disallowed, deny_kinds=deny_kinds
    )
    # 不在禁用表、kind 也不是文件/执行类：放行
    assert tool_allowed(
        _call("SomeFutureTool", "other"), disallowed=disallowed, deny_kinds=deny_kinds
    )
    # 默认策略下同一批工具都放行
    assert tool_allowed(_call("Bash", "execute"))
    assert tool_allowed(_call("TodoWrite", "other"))


def test_permission_without_options_is_cancelled() -> None:
    assert permission_outcome(
        {"toolCall": _call("mcp__x__y"), "options": []},
        cli="claude",
        permission_mode="bypassPermissions",
    ) == {"outcome": {"outcome": "cancelled"}}
    # 收紧模式下只有 allow_once 可选：拒绝不降级成 allow_always
    disallowed, deny_kinds = local_tools_policy(False)
    params = {"toolCall": _call("Bash", "execute"), "options": _options("allow_once")}
    assert permission_outcome(
        params,
        cli="claude",
        permission_mode="bypassPermissions",
        disallowed=disallowed,
        deny_kinds=deny_kinds,
    ) == {"outcome": {"outcome": "cancelled"}}


def test_locked_hint_replaces_adapter_copy() -> None:
    """拒绝路径不能再报 `input must be a string`，要给出「被服务端关了」的明确指路。"""
    assert "agent.local_tools_allowed" in LOCAL_TOOLS_DISABLED_HINT
    assert "配置中心" in LOCAL_TOOLS_DISABLED_HINT
    assert "input must be a string" not in LOCAL_TOOLS_DISABLED_HINT


# ---------------------------------------------------------------- 事件映射


def _update(session_update: str, **fields) -> dict:
    return {"sessionUpdate": session_update, **fields}


def test_mapper_maps_text_thinking_and_progress() -> None:
    mapper = AcpMapper("claude")
    out = mapper.map_update(
        _update("agent_message_chunk", content={"type": "text", "text": "你好"})
    )
    assert [(e.kind, e.payload, e.native_id) for e in out] == [
        ("text", {"text": "你好"}, "1")
    ]
    out = mapper.map_update(
        _update("agent_thought_chunk", content={"type": "text", "text": "想想"})
    )
    assert out[0].kind == "thinking"
    assert out[0].payload == {"text": "想想", "mode": "delta"}
    out = mapper.map_update(_update("plan", entries=[{"content": "a"}, {"content": "b"}]))
    assert out[0].kind == "progress"
    assert "2" in out[0].payload["message"]
    assert mapper.map_update(_update("available_commands_update")) == []


def test_mapper_maps_tool_call_and_result() -> None:
    mapper = AcpMapper("claude")
    out = mapper.map_update(
        _update(
            "tool_call",
            toolCallId="call-1",
            title="mcp__ashare-arena__quote_get",
            kind="other",
            status="pending",
            rawInput={"code": "600000"},
            _meta={"claudeCode": {"toolName": "mcp__ashare-arena__quote_get"}},
        )
    )
    payload = out[0].payload
    assert out[0].kind == "tool_call"
    assert out[0].native_id == "call-1"
    assert payload["name"] == "mcp__ashare-arena__quote_get"
    assert payload["kind"] == "mcp"
    assert payload["mcp"] == {"server": "ashare-arena", "tool": "quote_get"}
    assert payload["status"] == "pending"
    assert payload["input"] == {"code": "600000"}

    # 参数后到：同一个 call_id 再发一次 tool_call（前端按 call_id 覆盖）
    again = mapper.map_update(
        _update("tool_call_update", toolCallId="call-1", status="in_progress", rawInput={"code": "000001"})
    )
    assert again[0].kind == "tool_call"
    assert again[0].native_id == "call-1:1"
    assert again[0].payload["status"] == "running"
    assert again[0].payload["input"] == {"code": "000001"}

    done = mapper.map_update(
        _update(
            "tool_call_update",
            toolCallId="call-1",
            status="completed",
            content=[{"type": "text", "text": '{"fact":"10.00"}'}],
        )
    )
    assert done[0].kind == "tool_result"
    assert done[0].native_id == "call-1:2"
    assert done[0].payload["status"] == "ok"
    assert done[0].payload["content"] == '{"fact":"10.00"}'
    assert done[0].payload["truncated"] is False
    # 结果帧不带 name：服务端只能从同 call_id 的 tool_call 元数据还原工具名
    # （承诺履约按 `tools/<name>.py` 归一，见 commitment_tools.canonical_tool_name）。
    assert "name" not in done[0].payload

    failed = mapper.map_update(
        _update("tool_call_update", toolCallId="call-1", status="failed", rawOutput="boom")
    )
    assert failed[0].payload["status"] == "error"
    assert failed[0].payload["content"] == "boom"


def test_mapper_neutralizes_adapter_internal_mcp_startup() -> None:
    """adapter 自己的 MCP 启动回报不建工具卡：只留一行 progress（2026-11-25 反馈 #6）。

    codex-acp 2.11 把 MCP 启动也报成 `tool_call`，首帧即 `failed`。以前这里会建出一张
    红色失败卡，看着像 agent 的工具挂了；撞名的真实原因已在 `codex_mcp.py` 里改名避让，
    剩下的失败只是 adapter 内部步骤，映射成中性状态 + progress 留痕即可。
    """
    mapper = AcpMapper("codex")
    out = mapper.map_update(
        _update(
            "tool_call",
            toolCallId="mcp_startup.ashare-arena.9e4f42a3",
            title="MCP server ashare-arena was not started",
            kind="other",
            status="failed",
            content=[{"type": "text", "text": "already defines an MCP server with this name"}],
        )
    )

    assert [event.kind for event in out] == ["progress"]
    message = out[0].payload["message"]
    assert message.startswith("MCP 启动未完成（adapter 内部步骤，已忽略）：")
    assert "already defines an MCP server" in message
    assert "\n" not in message

    # 同一个 call_id 只留一行：后续 update 不再重复报
    assert (
        mapper.map_update(
            _update("tool_call_update", toolCallId="mcp_startup.ashare-arena.9e4f42a3", status="failed")
        )
        == []
    )

    ok = AcpMapper("codex").map_update(
        _update(
            "tool_call",
            toolCallId="mcp_startup.ashare-arena.7f00",
            title="MCP server ashare-arena started",
            status="completed",
        )
    )
    assert [event.kind for event in ok] == ["progress"]
    assert ok[0].payload["message"].startswith("MCP 已连接：")


def test_mapper_closes_tool_call_that_reports_terminal_state_upfront() -> None:
    """首帧 `tool_call` 就带终态时必须同时发 `tool_result`（2026-11-24 真实故障）。

    codex-acp 2.11 对图片查看 / 上下文压缩这类一次性工具只发一帧带
    `status:"failed"|"completed"` 的 `tool_call`，不再补 `tool_call_update`。以前这里把
    状态一律映射成 `pending`，也没有结果事件，卡片就永远停在「运行中」。
    """
    ok = AcpMapper("codex").map_update(
        _update(
            "tool_call",
            toolCallId="img-1",
            title="view image",
            kind="other",
            status="completed",
            content=[{"type": "text", "text": "已查看"}],
        )
    )
    assert [event.kind for event in ok] == ["tool_call", "tool_result"]
    assert ok[0].payload["status"] == "ok"
    assert ok[1].payload["status"] == "ok"



def test_mapper_maps_usage_from_quota_meta() -> None:
    mapper = AcpMapper("claude")
    out = mapper.map_update(
        _update(
            "usage_update",
            used=1000,
            size=200000,
            cost={"amount": 0.0123, "currency": "USD"},
            _meta={
                "quota": {
                    "model": "claude-sonnet-4-5",
                    "token_count": {
                        "inputTokens": 10,
                        "outputTokens": 20,
                        "cachedInputTokens": 3,
                        "cachedWriteTokens": 1,
                    },
                }
            },
        )
    )
    payload = out[0].payload
    assert out[0].kind == "usage"
    assert payload["input_tokens"] == 10
    assert payload["output_tokens"] == 20
    assert payload["cache_read_tokens"] == 3
    assert payload["cache_write_tokens"] == 1
    assert payload["measured"] is True
    assert payload["source"] == "acp"
    assert payload["cost_usd"] == 0.0123
    assert payload["model"] == "claude-sonnet-4-5"
    assert payload["context_used"] == 1000
    assert payload["context_size"] == 200000
    assert payload["context_source"] == "acp_usage_update"
    assert isinstance(payload["context_updated_at"], float)
    # DSH 官方 adapter 只发 used/size：必须作为独立上下文事实发出，不补 0 分项。
    bare = mapper.map_update(_update("usage_update", used=10, size=100))
    assert len(bare) == 1
    assert bare[0].payload["measured"] is False
    assert bare[0].payload["context_used"] == 10
    assert bare[0].payload["context_size"] == 100
    assert "input_tokens" not in bare[0].payload or bare[0].payload["input_tokens"] == 0
    # 有花费但没分项：照发，measured=False 明说「不知道」
    cost_only = mapper.map_update(
        _update("usage_update", used=10, size=100, cost={"amount": 0.5, "currency": "USD"})
    )
    assert cost_only[0].payload["measured"] is False
    assert cost_only[0].payload["cost_usd"] == 0.5
    # 缺一项就不当完整快照（不估算另一个值）
    incomplete = mapper.map_update(_update("usage_update", used=10))
    assert incomplete == []


# ---------------------------------------------------------------- TurnWriter


class _FakeClient:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def turn_events(self, batch_id: str, events: list[dict]) -> dict:
        self.events.extend(events)
        return {"count": len(events)}


async def test_turn_writer_acp_kinds_and_native_ids() -> None:
    client = _FakeClient()
    writer = TurnWriter(client, batch_id="b1", run_id="run-9", text_kind="text", native_ids=True)
    await writer.start()
    await writer.delta("你")
    await writer.delta("好")
    await writer.flush()
    await writer.thinking_delta("想")
    await writer.thinking_delta("想")
    await writer.flush_thinking_delta()
    await writer.tool_call({"call_id": "c1", "name": "Bash", "status": "pending"})
    await writer.tool_result({"call_id": "c1", "status": "ok"})
    usage = {"input_tokens": 1, "output_tokens": 2, "measured": True, "source": "acp"}
    await writer.usage(usage)
    await writer.usage(dict(usage))  # 同一份快照重复上报 → 只发一次
    await writer.done("你好", stop_reason="end_turn")

    kinds = [event["kind"] for event in client.events]
    assert kinds == [
        "reset",
        "text",
        "thinking",
        "tool_call",
        "tool_result",
        "usage",
        "done",
    ]
    ids = [event["source_event_id"] for event in client.events]
    assert ids[0] == "run-9:reset:1"
    assert ids[1] == "run-9:text:2"
    assert ids[3] == "run-9:tool_call:c1"
    assert ids[4] == "run-9:tool_result:c1:result"
    assert client.events[2]["payload"] == {"text": "想想", "mode": "delta"}
    assert client.events[-1]["payload"]["stop_reason"] == "end_turn"


def test_cli_writer_keeps_delta_kind() -> None:
    """CLI 传输的事件形状必须逐字不变（存量前端/服务端零改动）。"""
    client = _FakeClient()
    writer = TurnWriter(client, batch_id="b1", run_id="run-1")
    assert writer.text_kind == "delta"
    assert writer._send_args("delta", {"text": "x"}) == {
        "kind": "delta",
        "payload": {"text": "x"},
        "source_event_id": "run-1:delta1",
    }


# ---------------------------------------------------------------- 端到端（假 adapter）

_FAKE_ADAPTER = r'''
import json
import sys

# 真实 adapter 都是 UTF-8（Node）；测试用 Python 进程，显式统一编码，别让代码页干扰
sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

# 真实 adapter 会把诊断/告警写到 stderr；成功轮不能混进 result.stderr。
sys.stderr.write(
    "(node:123) [CLAUDE_SDK_CAN_USE_TOOL_SHADOWED] Warning: canUseTool will not be invoked\n"
    "[session/create] phase=validate-cwd durationMs=1\n"
)
sys.stderr.flush()

session = {}

def update(payload):
    send({"jsonrpc": "2.0", "method": "session/update",
          "params": {"sessionId": session["id"], "update": payload}})

for raw in sys.stdin:
    msg = json.loads(raw)
    method = msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"mcpCapabilities": {"http": True, "sse": True}},
        }})
    elif method == "session/new":
        session["id"] = "sess-acp-1"
        session["mcp"] = msg["params"].get("mcpServers")
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {
            "sessionId": "sess-acp-1",
            "modes": {
                "currentModeId": "default",
                "availableModes": [{"id": "default"}, {"id": "bypassPermissions"}],
            },
        }})
    elif method == "session/set_mode":
        mode = msg["params"]["modeId"]
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {
            "modes": {
                "currentModeId": mode,
                "availableModes": [{"id": "default"}, {"id": "bypassPermissions"}],
            },
        }})
    elif method == "session/prompt":
        session["prompt_id"] = msg["id"]
        update({"sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": "想一想"}})
        update({"sessionUpdate": "tool_call", "toolCallId": "call-1",
                "title": "mcp__ashare-arena__quote_get", "kind": "other", "status": "pending",
                "rawInput": {"code": "600000"},
                "_meta": {"claudeCode": {"toolName": "mcp__ashare-arena__quote_get"}}})
        send({"jsonrpc": "2.0", "id": 9001, "method": "session/request_permission",
              "params": {"sessionId": session["id"],
                         "toolCall": {"toolCallId": "call-1",
                                      "title": "mcp__ashare-arena__quote_get",
                                      "kind": "other"},
                         "options": [{"optionId": "opt-allow", "kind": "allow_once", "name": "允许"},
                                     {"optionId": "opt-deny", "kind": "reject_once", "name": "拒绝"}]}})
    elif msg.get("id") == 9001:
        answer = json.dumps(msg.get("result"), ensure_ascii=False)
        update({"sessionUpdate": "tool_call_update", "toolCallId": "call-1",
                "status": "completed",
                "content": [{"type": "text", "text": answer}]})
        update({"sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "你好"}})
        update({"sessionUpdate": "usage_update", "used": 100, "size": 200000,
                "_meta": {"quota": {"token_count": {"inputTokens": 10, "outputTokens": 20}}}})
        # 真实 adapter（v1/acp-agent.ts turnOutcome）把本轮分项与 _meta.quota 挂在响应上
        send({"jsonrpc": "2.0", "id": session["prompt_id"], "result": {
            "stopReason": "end_turn",
            "usage": {"inputTokens": 12, "outputTokens": 25,
                      "cachedReadTokens": 3, "cachedWriteTokens": 5, "totalTokens": 45},
            "_meta": {"quota": {"token_count": {
                "inputTokens": 12, "outputTokens": 25, "cachedInputTokens": 3,
                "cachedWriteTokens": 5, "totalTokens": 45},
                "model_usage": [{"model": "sonnet", "token_count": {}}]}}}})
'''


async def test_run_acp_streaming_end_to_end_with_fake_adapter(tmp_path: Path) -> None:
    script = tmp_path / "fake_acp.py"
    script.write_text(_FAKE_ADAPTER, encoding="utf-8")
    texts: list[str] = []
    thinking: list[str] = []
    tools: list[dict] = []
    results: list[dict] = []
    usages: list[dict] = []
    progress: list[str] = []

    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="看一下 600000",
        cwd=tmp_path,
        session_id="wake:1",
        mcp_servers=acp.arena_mcp_servers(
            "http://127.0.0.1:8700", api_key="k-123", session_id="wake:1"
        ),
        timeout=30,
        on_text=lambda text: _append(texts, text),
        on_thinking=lambda text: _append(thinking, text),
        on_tool_call=lambda payload: _append(tools, payload),
        on_tool_result=lambda payload: _append(results, payload),
        on_usage_event=lambda payload: _append(usages, payload),
        on_progress=lambda message: _append(progress, message),
    )

    assert result.ok, result.stderr
    assert result.stop_reason == "end_turn"
    assert result.session_id == "sess-acp-1"
    assert texts == ["你好"]
    assert thinking == ["想一想"]
    assert tools[0]["name"] == "mcp__ashare-arena__quote_get"
    assert results[0]["status"] == "ok"
    # 客户端必须应答 request_permission：假 adapter 把收到的 result 原样回灌
    assert '"optionId": "opt-allow"' in results[0]["content"]
    assert usages[0]["measured"] is True
    # 响应里的分项要并进本轮用量：只认 usage_update 的话这里只有 30
    assert usages[-1]["measured"] is True
    assert usages[-1]["model"] == "sonnet"
    assert result.token_usage.total == 45
    assert result.token_usage.measured is True
    assert progress == [] or isinstance(progress[0], str)
    # 成功轮的结构化 error 为空；adapter 原始 stderr 只进排障字段。
    assert result.stderr == ""
    assert "[CLAUDE_SDK_CAN_USE_TOOL_SHADOWED]" in result.debug_stderr
    assert "[session/create] phase=validate-cwd" in result.debug_stderr


_FAILING_NOISY_ADAPTER = r'''
import json
import sys

sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

sys.stderr.write(
    "(node:123) [CLAUDE_SDK_CAN_USE_TOOL_SHADOWED] Warning: canUseTool will not be invoked\n"
    "[llm-deepseek-account] model listing from https://api.deepseek.com/models loaded 2 model(s), skipped 0 row(s)\n"
    "[llm-deepseek-api-key] model listing from https://api.deepseek.com/models loaded 2 model(s), skipped 0 row(s)\n"
    "claude auth status did not answer within 5 s; the identity is not refreshed\n"
)
sys.stderr.flush()

for raw in sys.stdin:
    msg = json.loads(raw)
    method = msg.get("method")
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"mcpCapabilities": {"http": True, "sse": True}},
        }}), flush=True)
    elif method == "session/new":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "error": {
            "code": -32602, "message": "bad config value",
        }}), flush=True)
'''


async def test_run_acp_failure_keeps_structured_error_apart_from_adapter_stderr(
    tmp_path: Path,
) -> None:
    """adapter 失败时气泡/日志拿到的 stderr 只能是结构化错误，不混子进程噪声（item 561/562）。"""
    script = tmp_path / "fake_noisy.py"
    script.write_text(_FAILING_NOISY_ADAPTER, encoding="utf-8")

    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        session_id="wake:1",
        mcp_servers=acp.arena_mcp_servers(
            "http://127.0.0.1:8700", api_key="k-123", session_id="wake:1"
        ),
        timeout=30,
    )

    assert not result.ok
    assert result.error_code == "protocol"
    assert "bad config value" in result.stderr
    assert "CLAUDE_SDK_CAN_USE_TOOL_SHADOWED" not in result.stderr
    assert "[llm-deepseek-account]" not in result.stderr
    assert "claude auth status did not answer" not in result.stderr
    assert "[CLAUDE_SDK_CAN_USE_TOOL_SHADOWED]" in result.debug_stderr
    assert "[llm-deepseek-account]" in result.debug_stderr
    assert "claude auth status did not answer" in result.debug_stderr


def test_usage_from_prompt_result_prefers_quota_token_count() -> None:
    payload = acp.usage_from_prompt_result(
        {
            "stopReason": "end_turn",
            "usage": {"inputTokens": 1, "outputTokens": 2},
            "_meta": {
                "quota": {
                    "token_count": {
                        "inputTokens": 12,
                        "outputTokens": 25,
                        "cachedInputTokens": 3,
                        "cachedWriteTokens": 5,
                        "totalTokens": 45,
                    },
                    "model_usage": [{"model": "sonnet"}],
                }
            },
        }
    )
    assert payload is not None
    assert payload["input_tokens"] == 12
    assert payload["cache_read_tokens"] == 3
    assert payload["cache_write_tokens"] == 5
    assert payload["measured"] is True
    assert payload["source"] == "acp"
    assert payload["model"] == "sonnet"


def test_usage_from_prompt_result_returns_none_without_counts() -> None:
    assert acp.usage_from_prompt_result({"stopReason": "end_turn"}) is None
    assert acp.usage_from_prompt_result({"usage": {}}) is None


def test_usage_update_snapshots_are_maxed_not_summed() -> None:
    """ACP 的 `usage_update` 是**累计快照**：一轮里两条通知取大，不能相加。

    真机（item 224，`turn-run-1029`）一轮就有两条 usage 事件：先是一条只有
    `cost_usd=5.0153` 的未计量通知，再是带四个计数的实测快照。口径：

    - 未计量的那条不许把 `measured` 翻成 true，也不许把计数写成 0（它说的是「花了
      5.0153 美元」，不是「消耗 0 token」）；
    - 实测快照之间取大（相加会把上下文算两遍，预算直接翻倍）。
    """
    usage = TokenUsage().grown(
        acp.token_usage_of({"source": "acp", "cost_usd": 5.0153, "measured": False})
    )
    assert usage.measured is False
    assert usage.total == 0

    usage = usage.grown(
        acp.token_usage_of(
            {
                "source": "acp",
                "measured": True,
                "input_tokens": 373_270,
                "output_tokens": 2_936,
                "cache_read_tokens": 968_832,
                "cache_write_tokens": 0,
            }
        )
    )
    assert usage.measured is True
    assert (usage.input, usage.output, usage.cache_read, usage.cache_write) == (
        373_270,
        2_936,
        968_832,
        0,
    )
    assert usage.total == 1_345_038

    # 再来一条更大的累计快照（真机是 `session/prompt` 响应里的分项）：取大，不累加
    usage = usage.grown(
        acp.token_usage_of(
            {
                "source": "acp",
                "measured": True,
                "input_tokens": 400_000,
                "output_tokens": 3_000,
                "cache_read_tokens": 968_832,
            }
        )
    )
    assert usage.total == 400_000 + 3_000 + 968_832


async def test_run_acp_streaming_missing_adapter_reports_error(tmp_path: Path) -> None:
    result = await run_acp_streaming(
        cli="claude",
        command=str(tmp_path / "no-such-adapter.exe"),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
    )
    assert result.exit_code == 127
    assert result.error_code == "crash"
    assert "启动失败" in result.stderr
    assert not result.ok


async def test_run_acp_streaming_protocol_error_when_session_new_fails(tmp_path: Path) -> None:
    script = tmp_path / "bad_acp.py"
    script.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    msg = json.loads(raw)\n"
        "    if msg.get('method') == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'protocolVersion': 1}}), flush=True)\n"
        "    elif msg.get('method') == 'session/new':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'error': {'code': -32000, 'message': 'not logged in'}}), flush=True)\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
    )
    assert result.error_code == "auth"
    assert "not logged in" in result.stderr


async def test_run_acp_streaming_prompt_too_long_is_not_a_startup_failure(
    tmp_path: Path,
) -> None:
    """`session/prompt` 的 agent 错误（Prompt is too long）不能当成 adapter 起不来降级 cli。"""
    from app.agent.listener.runner import PRESETS
    from app.agent.listener.transport import select_transport

    script = tmp_path / "prompt_too_long.py"
    script.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    msg = json.loads(raw)\n"
        "    method = msg.get('method')\n"
        "    if method == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'protocolVersion': 1}}), flush=True)\n"
        "    elif method == 'session/new':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'sessionId': 'sess-long'}}), flush=True)\n"
        "    elif method == 'session/prompt':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'error': {'code': -32603, 'message': 'Prompt is too long'}}), flush=True)\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        allow_web=True,
    )

    assert result.ok is False
    assert result.exit_code == 1
    assert result.prompt_started is True
    assert result.error_code == "protocol"
    assert "Prompt is too long" in result.stderr
    selection = select_transport(
        "claude",
        PRESETS["claude"],
        configured="auto",
        detect=lambda *args, **kwargs: {
            "available": True,
            "path": str(script),
            "reason": "",
            "source": "PATH",
        },
    )
    assert selection.fallback_after_failure(selection.transport, result) is None


async def _append(bucket: list, value) -> None:
    bucket.append(value)


_SOFT_TIMEOUT_ADAPTER = r'''
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

session = {}
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"mcpCapabilities": {"http": True, "sse": True}},
        }})
    elif method == "session/new":
        session["id"] = "sess-soft"
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "sess-soft"}})
    elif method == "session/prompt":
        # 故意不回包：等软超时发来的 session/cancel
        session["prompt_id"] = msg["id"]
    elif method == "session/cancel":
        # 软收尾成功：正常回一个 stopReason=cancelled 的响应，然后退出
        send({"jsonrpc": "2.0", "id": session["prompt_id"], "result": {
            "stopReason": "cancelled",
            "usage": {"inputTokens": 5, "outputTokens": 5, "totalTokens": 10},
        }})
        break
'''


async def test_acp_soft_timeout_wraps_up_via_session_cancel(tmp_path: Path) -> None:
    """非对话轮软超时：走 `session/cancel` 先礼后兵，软收尾成功不硬杀、不记 cancelled。"""
    script = tmp_path / "fake_acp_soft.py"
    script.write_text(_SOFT_TIMEOUT_ADAPTER, encoding="utf-8")

    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="跑一个长行情批",
        cwd=tmp_path,
        session_id="wake:soft",
        timeout=30,
        soft_timeout=0.5,
        allow_web=True,
    )

    assert result.soft_timed_out is True
    assert result.soft_wrapup_failed is False
    assert result.timed_out is False  # 软收尾成功：没走硬杀
    assert result.cancelled is False  # 软收尾发出的 cancel 不算用户中断
    assert result.ok is False
    assert result.duration_s < 20  # 0.5s 软超时，不能等满 30s 硬超时


_SOFT_TIMEOUT_HANG_ADAPTER = r'''
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "sess-soft-hang"}})
    elif method == "session/prompt":
        pass  # 不回包
    elif method == "session/cancel":
        pass  # 故意不理软收尾的 cancel：逼出宽限超时后的回落硬杀
'''


async def test_acp_soft_timeout_wrapup_failure_clears_created_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """软超时收尾失败回落硬杀：进程被杀后本轮新建会话号失效，不再上报（P3-6）。"""
    from app.agent.listener.acp import transport as transport_module

    monkeypatch.setattr(transport_module, "SOFT_WRAPUP_GRACE_SECONDS", 0.3)
    script = tmp_path / "fake_acp_soft_hang.py"
    script.write_text(_SOFT_TIMEOUT_HANG_ADAPTER, encoding="utf-8")

    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="跑一个长行情批",
        cwd=tmp_path,
        session_id="wake:soft-hang",
        timeout=30,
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
    assert result.duration_s < 20


async def test_run_acp_dsh_resume_config_and_context_usage(tmp_path: Path) -> None:
    """DSH 官方 v1 契约：sessionCapabilities.resume、configOptions、仅 used/size usage_update。"""
    script = tmp_path / "fake_dsh_acp.py"
    script.write_text(
        "import json, sys\n"
        "def send(obj): print(json.dumps(obj), flush=True)\n"
        "configs = [\n"
        " {'id':'model','name':'模型','type':'select','currentValue':'m1','options':[{'value':'m1'},{'value':'m2'}]},\n"
        " {'id':'reasoning_effort','name':'推理强度','type':'select','currentValue':'low','options':[{'value':'low'},{'value':'high'}]},\n"
        "]\n"
        "sid = ''\n"
        "for raw in sys.stdin:\n"
        "    msg = json.loads(raw); method = msg.get('method'); mid = msg.get('id')\n"
        "    if method == 'initialize':\n"
        "        send({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'authMethods':[],\n"
        "              'agentCapabilities':{'mcpCapabilities':{'http':True},'sessionCapabilities':{'resume':{}}},\n"
        "              'agentInfo':{'name':'deepseek-harness-acp'}}})\n"
        "    elif method in ('session/new','session/resume'):\n"
        "        sid = msg['params'].get('sessionId') or 'sess-dsh-1'\n"
        "        send({'jsonrpc':'2.0','id':mid,'result':{'sessionId':sid,'configOptions':configs}})\n"
        "    elif method == 'session/set_config_option':\n"
        "        p = msg['params']; assert p['configId'] in ('model','reasoning_effort')\n"
        "        for c in configs:\n"
        "            if c['id'] == p['configId']:\n"
        "                assert p['value'] in [o['value'] for o in c['options']]\n"
        "                c['currentValue'] = p['value']\n"
        "        send({'jsonrpc':'2.0','id':mid,'result':{'configOptions':configs}})\n"
        "    elif method == 'session/prompt':\n"
        "        send({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{\n"
        "              'sessionUpdate':'usage_update','used':321,'size':131072}}})\n"
        "        send({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{\n"
        "              'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'ok'}}}})\n"
        "        send({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}})\n",
        encoding="utf-8",
    )
    usages: list[TokenUsage] = []
    result = await run_acp_streaming(
        cli="dsh",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        resume_session_id="previous-session",
        resume_prompt="again",
        timeout=10,
        on_usage=lambda u: _append(usages, u),
        config_values={"model": "m2", "reasoning_effort": "high"},
    )
    assert result.ok, result.stderr
    assert result.session_reused is True
    assert result.session_id == "previous-session"
    assert result.token_usage.measured is False
    assert result.token_usage.context_used == 321
    assert result.token_usage.context_size == 131072
    assert result.token_usage.context_source == "acp_usage_update"
    assert result.token_usage.context_at is not None
    assert usages and usages[-1].context_used == 321
    by_id = {item["id"]: item for item in result.config_options}
    assert by_id["model"]["currentValue"] == "m2"
    assert by_id["reasoning_effort"]["currentValue"] == "high"


async def test_run_acp_config_rejects_unadvertised_value(tmp_path: Path) -> None:
    script = tmp_path / "fake_bad_config.py"
    script.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    msg = json.loads(raw); m = msg.get('method')\n"
        "    if m == 'initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'protocolVersion':1,\n"
        "          'agentCapabilities':{'sessionCapabilities':{'resume':{}}}}}), flush=True)\n"
        "    elif m == 'session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'sessionId':'s',\n"
        "          'configOptions':[{'id':'reasoning_effort','name':'r','type':'select','currentValue':'low',\n"
        "          'options':[{'value':'low'},{'value':'high'}]}]}}), flush=True)\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="dsh",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        config_values={"reasoning_effort": "max"},
    )
    assert result.ok is False
    assert result.error_code == "protocol"
    assert "不在 adapter 广告的选项内" in result.stderr


async def test_run_acp_advertised_auth_methods_do_not_block_turn(tmp_path: Path) -> None:
    """`initialize.authMethods` 是能力广告而非「当前未登录」判据（item 547）。

    `codex-acp` 2.11.0 的 `getCodexAuthMethods()` 无论是否已登录都返回 ApiKey/ChatGPT
    等方法；旧实现「非空即认证失败」把已登录会话整轮拦下。广告非空不应阻断本轮。
    """
    script = tmp_path / "fake_auth_advertised.py"
    script.write_text(
        "import json, sys\n"
        "def send(obj): print(json.dumps(obj), flush=True)\n"
        "sid = ''\n"
        "for raw in sys.stdin:\n"
        "    msg = json.loads(raw); method = msg.get('method'); mid = msg.get('id')\n"
        "    if method == 'initialize':\n"
        "        send({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,\n"
        "              'authMethods':[{'id':'api-key','name':'API Key'},\n"
        "                             {'id':'chat-gpt','name':'ChatGPT'}],\n"
        "              'agentCapabilities':{'sessionCapabilities':{'resume':{}}}}})\n"
        "    elif method == 'session/new':\n"
        "        sid = 'sess-advertised'\n"
        "        send({'jsonrpc':'2.0','id':mid,'result':{'sessionId':sid}})\n"
        "    elif method == 'session/prompt':\n"
        "        send({'jsonrpc':'2.0','method':'session/update','params':{\n"
        "              'sessionId':sid,'update':{'sessionUpdate':'agent_message_chunk',\n"
        "              'content':{'type':'text','text':'OK'}}}})\n"
        "        send({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}})\n",
        encoding="utf-8",
    )
    texts: list[str] = []
    result = await run_acp_streaming(
        cli="codex",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        allow_web=True,
        on_text=lambda text: _append(texts, text),
    )
    assert result.ok, result.stderr
    assert result.error_code == ""
    assert result.prompt_started is True
    assert result.session_id == "sess-advertised"
    assert texts == ["OK"]


async def test_run_acp_auth_required_rpc_error_fails_closed(tmp_path: Path) -> None:
    """真正的认证要求是 adapter 的 `authRequired` 错误（`Authentication required`），按 auth 失败收场。

    即使 initialize 广告了 authMethods，也只有 adapter 明确报认证错误才失败（通用 -32000
    如 `no such session`/quota 不算）；且不得因 systemPrompt 换参数重试（只发一次
    `session/new`），也不进入 prompt。
    """
    script = tmp_path / "fake_auth_required.py"
    calls = tmp_path / "calls.txt"
    script.write_text(
        "import json, sys\n"
        f"calls = {str(calls)!r}\n"
        "def send(obj): print(json.dumps(obj), flush=True)\n"
        "for raw in sys.stdin:\n"
        "    msg = json.loads(raw); method = msg.get('method'); mid = msg.get('id')\n"
        "    if method:\n"
        "        with open(calls, 'a', encoding='utf-8') as fh: fh.write(method + '\\n')\n"
        "    if method == 'initialize':\n"
        "        send({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,\n"
        "              'authMethods':[{'id':'chat-gpt','name':'ChatGPT'}],\n"
        "              'agentCapabilities':{'sessionCapabilities':{'systemPrompt':{}}}}})\n"
        "    elif method == 'session/new':\n"
        "        send({'jsonrpc':'2.0','id':mid,'error':{'code':-32000,\n"
        "              'message':'Authentication required'}})\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="codex",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        system_prompt="system",
        system_mode="auto",
        timeout=10,
    )
    assert result.ok is False
    assert result.error_code == "auth"
    assert result.prompt_started is False
    assert result.session_id == ""
    assert "Authentication required" in result.stderr
    assert calls.read_text(encoding="utf-8").splitlines() == ["initialize", "session/new"]


def test_classify_error_auth_required_message_is_auth() -> None:
    """adapter 明确认证要求（`Authentication required`）归 auth；通用协议错不归 auth。"""
    assert classify_error("session/new 失败：Authentication required") == "auth"
    assert classify_error("session/prompt 失败：Authentication required: Sign-in did not complete") == "auth"
    assert classify_error("initialize 失败：initialize failed") == "protocol"
    assert classify_error("session/resume 失败：Insufficient Balance: quota exceeded") == "quota"


async def test_run_acp_permission_mode_requires_advertised_and_set_mode(tmp_path: Path) -> None:
    script = tmp_path / "mode_acp.py"
    script.write_text(
        "import json, sys\n"
        "sid='s'\n"
        "for raw in sys.stdin:\n"
        "    msg=json.loads(raw); m=msg.get('method'); mid=msg.get('id')\n"
        "    if m=='initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'authMethods':[]}}),flush=True)\n"
        "    elif m=='session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':sid,'modes':{\n"
        "          'currentModeId':'default','availableModes':[{'id':'default','name':'Manual'},{'id':'plan','name':'Plan'}]}}}),flush=True)\n"
        "    elif m=='session/set_mode':\n"
        "        assert msg['params']['sessionId']==sid\n"
        "        mode=msg['params']['modeId']; assert mode=='plan'\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'modes':{'currentModeId':mode,'availableModes':[{'id':'default'},{'id':'plan'}]}}}),flush=True)\n"
        "    elif m=='session/prompt':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}}),flush=True)\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        permission_mode="plan",
        # 无限制轮：显式 plan 原样应用；受限轮 plan 不在闸兼容集（见 gate 用例）。
        allow_web=True,
    )
    assert result.ok, result.stderr
    assert result.permission_mode == "plan"
    assert result.available_permission_modes == ["default", "plan"]


async def test_run_acp_unadvertised_permission_mode_fails_closed(tmp_path: Path) -> None:
    script = tmp_path / "no_modes_acp.py"
    script.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    msg=json.loads(raw); m=msg.get('method'); mid=msg.get('id')\n"
        "    if m=='initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'authMethods':[]}}),flush=True)\n"
        "    elif m=='session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'s'}}),flush=True)\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="dsh",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        permission_mode="plan",
    )
    assert result.ok is False
    assert result.error_code == "protocol"
    assert result.prompt_started is False
    assert "不广告权限模式" in result.stderr
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""


async def test_run_acp_set_mode_rpc_error_does_not_report_created_session(
    tmp_path: Path,
) -> None:
    """建会话后 `session/set_mode` 回 JSON-RPC 错误：会话号不得再上报（R5-1）。"""
    calls = tmp_path / "calls-set-mode-error.log"
    script = tmp_path / "set_mode_error.py"
    script.write_text(
        "import json, sys\n"
        f"CALLS = {str(calls)!r}\n"
        "def logm(m):\n"
        "    with open(CALLS, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(m + '\\n')\n"
        "for raw in sys.stdin:\n"
        "    msg=json.loads(raw); m=msg.get('method'); mid=msg.get('id')\n"
        "    if m:\n"
        "        logm(m)\n"
        "    if m=='initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'authMethods':[],"
        "'agentCapabilities':{'sessionCapabilities':{'close':{}}}}}),flush=True)\n"
        "    elif m=='session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'s-rpc','modes':{\n"
        "          'currentModeId':'default','availableModes':[{'id':'default'},{'id':'bypassPermissions'}]}}}),flush=True)\n"
        "    elif m=='session/set_mode':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'error':{'code':-32602,"
        "'message':'bad mode ' + str(msg['params'].get('modeId'))}}),flush=True)\n"
        "    elif m=='session/close':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{}}),flush=True)\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        allow_web=True,
    )
    assert result.ok is False
    assert result.prompt_started is False
    assert "session/set_mode 失败" in result.stderr
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""
    lines = calls.read_text(encoding="utf-8").split()
    assert "session/prompt" not in lines


async def test_run_acp_unadvertised_explicit_mode_does_not_report_created_session(
    tmp_path: Path,
) -> None:
    """显式请求的模式不在 availableModes（`AcpProtocolError` 分支）：会话号不得再上报（R5-1）。"""
    script, _ = _write_mode_script(tmp_path, "explicit_mode_missing.py", ["plan", "acceptEdits"])
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        permission_mode="default",
        allow_web=True,
    )
    assert result.ok is False
    assert result.error_code == "protocol"
    assert "不在 adapter 广告的" in result.stderr
    assert result.prompt_started is False
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""


async def test_run_acp_set_mode_timeout_does_not_report_created_session(
    tmp_path: Path,
) -> None:
    """建会话后 `session/set_mode` 不回包（握手超时、进程被杀）：会话号不得上报（R5-2）。"""
    calls = tmp_path / "calls-set-mode-timeout.log"
    script = tmp_path / "set_mode_timeout.py"
    script.write_text(
        "import json, sys\n"
        f"CALLS = {str(calls)!r}\n"
        "def logm(m):\n"
        "    with open(CALLS, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(m + '\\n')\n"
        "for raw in sys.stdin:\n"
        "    msg=json.loads(raw); m=msg.get('method'); mid=msg.get('id')\n"
        "    if m:\n"
        "        logm(m)\n"
        "    if m=='initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'authMethods':[],"
        "'agentCapabilities':{'sessionCapabilities':{'close':{}}}}}),flush=True)\n"
        "    elif m=='session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'s-hang','modes':{\n"
        "          'currentModeId':'default','availableModes':[{'id':'default'},{'id':'bypassPermissions'}]}}}),flush=True)\n"
        "    elif m=='session/set_mode':\n"
        "        next(sys.stdin)\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=1.5,
        allow_web=True,
    )
    assert result.ok is False
    assert result.timed_out is True
    assert result.stop_reason == "timeout"
    assert result.prompt_started is False
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""
    lines = calls.read_text(encoding="utf-8").split()
    assert "session/prompt" not in lines


async def test_run_acp_set_mode_value_error_does_not_report_created_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """建会话后 set_mode 阶段抛非协议异常（`(OSError, ValueError)` 分支）：同样不上报（R5-2）。"""
    from app.agent.listener.acp import transport as transport_module

    original_wait_handshake = transport_module._wait_handshake

    async def broken_wait_handshake(awaitable, *, phase: str, budget: float):
        if phase == "session/set_mode":
            close = getattr(awaitable, "close", None)
            if close is not None:
                close()
            raise ValueError("假异常：set_mode 阶段的非协议失败")
        return await original_wait_handshake(awaitable, phase=phase, budget=budget)

    monkeypatch.setattr(transport_module, "_wait_handshake", broken_wait_handshake)
    calls = tmp_path / "calls-set-mode-value.log"
    script, _ = _write_mode_script(
        tmp_path, "value_error_after_new.py", ["default", "bypassPermissions"], calls=calls
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        allow_web=True,
    )
    assert result.ok is False
    assert result.error_code == "protocol"
    assert result.prompt_started is False
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""
    lines = calls.read_text(encoding="utf-8").split()
    assert "session/prompt" not in lines


async def test_run_acp_prompt_exit_does_not_report_created_session(
    tmp_path: Path,
) -> None:
    """prompt 已发出后 adapter 进程退出：进程死了会话号同样失效，不再上报（R5-5）。"""
    script = tmp_path / "prompt_exit.py"
    script.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    msg=json.loads(raw); m=msg.get('method'); mid=msg.get('id')\n"
        "    if m=='initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'authMethods':[],"
        "'agentCapabilities':{'sessionCapabilities':{'close':{}}}}}),flush=True)\n"
        "    elif m=='session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'s-pe','modes':{\n"
        "          'currentModeId':'bypassPermissions','availableModes':[{'id':'bypassPermissions'}]}}}),flush=True)\n"
        "    elif m=='session/set_mode':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'modes':{\n"
        "          'currentModeId':msg['params']['modeId'],'availableModes':[{'id':'bypassPermissions'}]}}}),flush=True)\n"
        "    elif m=='session/prompt':\n"
        "        sys.exit(0)\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        allow_web=True,
    )
    assert result.ok is False
    assert result.error_code == "crash"
    assert result.prompt_started is True
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""


async def test_run_acp_prompt_timeout_does_not_report_created_session(
    tmp_path: Path,
) -> None:
    """prompt 阶段硬超时（杀进程）：本轮新建会话已死，不再上报（R5-5）。"""
    script, _ = _write_mode_script(
        tmp_path, "prompt_hang.py", ["bypassPermissions"]
    )
    source = script.read_text(encoding="utf-8")
    script.write_text(
        source.replace(
            "elif m=='session/prompt':",
            "elif m=='session/prompt':\n"
            "        next(sys.stdin)",
        ),
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=1.5,
        allow_web=True,
    )
    assert result.ok is False
    assert result.timed_out is True
    assert result.stop_reason == "timeout"
    assert result.prompt_started is True
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""


async def test_run_acp_default_full_applies_real_mode_and_verifies(tmp_path: Path) -> None:
    script = tmp_path / "full_mode_acp.py"
    script.write_text(
        "import json, sys\n"
        "sid='s'\n"
        "for raw in sys.stdin:\n"
        "    msg=json.loads(raw); m=msg.get('method'); mid=msg.get('id')\n"
        "    if m=='initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'authMethods':[]}}),flush=True)\n"
        "    elif m=='session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':sid,'modes':{\n"
        "          'currentModeId':'default','availableModes':[{'id':'default'},{'id':'bypassPermissions'}]}}}),flush=True)\n"
        "    elif m=='session/set_mode':\n"
        "        assert msg['params']['modeId']=='bypassPermissions', msg\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'modes':{'currentModeId':'bypassPermissions','availableModes':[{'id':'default'},{'id':'bypassPermissions'}]}}}),flush=True)\n"
        "    elif m=='session/prompt':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}}),flush=True)\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        permission_mode="bypassPermissions",
        permission_mode_default=True,
        # 无本地工具/出网限制：默认 full 可以正常应用（有任一限制时会降档，见 gate 用例）。
        allow_web=True,
    )
    assert result.ok, result.stderr
    assert result.permission_mode == "bypassPermissions"
    assert result.permission_mode_requested == "bypassPermissions"
    assert result.permission_mode_status == "in_effect"


async def test_run_acp_default_full_downgrades_honestly_to_partial(tmp_path: Path) -> None:
    script = tmp_path / "codex_modes_acp.py"
    script.write_text(
        "import json, sys\n"
        "sid='s'\n"
        "for raw in sys.stdin:\n"
        "    msg=json.loads(raw); m=msg.get('method'); mid=msg.get('id')\n"
        "    if m=='initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'authMethods':[]}}),flush=True)\n"
        "    elif m=='session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':sid,'modes':{\n"
        "          'currentModeId':'read-only','availableModes':[{'id':'read-only'},{'id':'workspace-write'},{'id':'agent'}]}}}),flush=True)\n"
        "    elif m=='session/set_mode':\n"
        "        mode=msg['params']['modeId']; assert mode=='agent', msg\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'modes':{'currentModeId':mode,'availableModes':[{'id':'agent'}]}}}),flush=True)\n"
        "    elif m=='session/prompt':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}}),flush=True)\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="codex",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        permission_mode="agent-full-access",
        permission_mode_default=True,
        allow_web=True,
    )
    assert result.ok, result.stderr
    assert result.permission_mode == "agent"
    assert result.permission_mode_requested == "agent-full-access"
    assert result.permission_mode_status == "partial"
    assert "未被 adapter 广告" in result.permission_mode_detail


async def test_run_acp_restricted_turn_downgrades_away_from_full(tmp_path: Path) -> None:
    """有出网限制时不得请求 full（full 不发 request_permission）：换成受限模式。"""
    script = tmp_path / "gated_modes_acp.py"
    script.write_text(
        "import json, sys\n"
        "sid='s'\n"
        "for raw in sys.stdin:\n"
        "    msg=json.loads(raw); m=msg.get('method'); mid=msg.get('id')\n"
        "    if m=='initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'authMethods':[]}}),flush=True)\n"
        "    elif m=='session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':sid,'modes':{\n"
        "          'currentModeId':'default','availableModes':[{'id':'default'},{'id':'bypassPermissions'}]}}}),flush=True)\n"
        "    elif m=='session/set_mode':\n"
        "        mode=msg['params']['modeId']; assert mode=='default', msg\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'modes':{'currentModeId':mode,'availableModes':[{'id':mode}]}}}),flush=True)\n"
        "    elif m=='session/prompt':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}}),flush=True)\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        permission_mode="bypassPermissions",
        permission_mode_default=True,
        allow_web=False,
    )
    assert result.ok, result.stderr
    assert result.permission_mode == "default"
    assert result.permission_mode_requested == "default"
    assert result.permission_mode_status == "partial"
    assert "工具闸无法执行" in result.permission_mode_detail


async def test_run_acp_gate_without_restricted_mode_fails_closed(tmp_path: Path) -> None:
    """adapter 只广告 full：限制轮没有可用受限模式 → 明确错误码，不静默用 full。"""
    script = tmp_path / "full_only_acp.py"
    script.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    msg=json.loads(raw); m=msg.get('method'); mid=msg.get('id')\n"
        "    if m=='initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'authMethods':[]}}),flush=True)\n"
        "    elif m=='session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'s','modes':{\n"
        "          'currentModeId':'bypassPermissions','availableModes':[{'id':'bypassPermissions'}]}}}),flush=True)\n"
        "    elif m=='session/prompt':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}}),flush=True)\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        allow_web=False,
    )
    assert result.ok is False
    assert result.error_code == "permission_gate_unavailable"
    assert result.prompt_started is False
    assert "full 模式" in result.stderr and "fail-closed" in result.stderr


def _write_mode_script(
    tmp_path: Path,
    name: str,
    modes: list[str],
    calls: Path | None = None,
    advertise_close: bool = True,
) -> tuple[Path, str]:
    """写一个广告给定 modes 的假 adapter，返回 (路径, 脚本名)。

    `advertise_close=False` 用于钉住「adapter 没有 `session/close` 能力」的清理边界：
    失败轮只能发 `session/cancel`，adapter 侧会话记录留到进程退出。
    """
    session_caps = "{'close':{}}" if advertise_close else "{}"
    script = tmp_path / name
    if calls is None:
        call_log = "def logm(m):\n    pass\n"
    else:
        call_log = (
            "def logm(m):\n"
            f"    with open({str(calls)!r}, 'a', encoding='utf-8') as fh:\n"
            "        fh.write(m + '\\n')\n"
        )
    script.write_text(
        "import json, sys\n"
        "sid='s'\n"
        f"modes={modes!r}\n"
        + call_log +
        "for raw in sys.stdin:\n"
        "    msg=json.loads(raw); m=msg.get('method'); mid=msg.get('id')\n"
        "    if m:\n"
        "        logm(m)\n"
        "    if m=='initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'authMethods':[],'agentCapabilities':{'sessionCapabilities':"
        + session_caps
        + "}}}),flush=True)\n"
        "    elif m=='session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':sid,'modes':{\n"
        "          'currentModeId':modes[0],'availableModes':[{'id':m} for m in modes]}}}),flush=True)\n"
        "    elif m=='session/close':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{}}),flush=True)\n"
        "    elif m=='session/set_mode':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'modes':{'currentModeId':msg['params']['modeId'],'availableModes':[{'id':m} for m in modes]}}}),flush=True)\n"
        "    elif m=='session/prompt':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}}),flush=True)\n",
        encoding="utf-8",
    )
    return script, script.name


async def test_gate_compatible_table_unit() -> None:
    """按限制种类选闸兼容模式：表本身驱动选择（纯函数级）。"""
    all_modes = ["default", "acceptEdits", "plan", "auto", "bypassPermissions"]
    # claude 两种限制都只允许 default（plan 待真实 adapter 探针验证后再考虑）
    assert restricted_permission_mode(
        "claude", all_modes, local_tools_allowed=False, allow_web=True
    ) == "default"
    assert restricted_permission_mode(
        "claude", all_modes, local_tools_allowed=False, allow_web=False
    ) == "default"
    assert restricted_permission_mode(
        "claude", all_modes, local_tools_allowed=True, allow_web=False
    ) == "default"
    # 只广告 plan + 自动放行模式：plan 不在兼容集，按空串 fail-closed 处理
    assert restricted_permission_mode(
        "claude", ["plan", "acceptEdits", "auto"], local_tools_allowed=False
    ) == ""
    assert restricted_permission_mode(
        "claude", ["plan"], local_tools_allowed=True, allow_web=False
    ) == ""
    # 广告里只有自动放行模式 → 空串（fail-closed 由调用方执行）
    assert restricted_permission_mode(
        "claude", ["acceptEdits", "auto"], local_tools_allowed=False
    ) == ""
    assert restricted_permission_mode(
        "claude", ["acceptEdits", "auto"], allow_web=False
    ) == ""
    # codex：本地工具全禁只允许 read-only；仅禁网允许 workspace-write/read-only
    codex_modes = ["read-only", "workspace-write", "agent", "agent-full-access"]
    assert restricted_permission_mode(
        "codex", codex_modes, local_tools_allowed=False
    ) == "read-only"
    assert restricted_permission_mode(
        "codex", codex_modes, local_tools_allowed=False, allow_web=False
    ) == "read-only"
    assert restricted_permission_mode(
        "codex", codex_modes, allow_web=False
    ) == "workspace-write"
    assert restricted_permission_mode(
        "codex", ["agent", "agent-full-access"], allow_web=False
    ) == ""
    # 无限制/未知 provider 不参与
    assert restricted_permission_mode("claude", all_modes) == ""
    assert restricted_permission_mode("echo", all_modes, allow_web=False) == ""


async def test_gate_compatible_request_detail_explains_exclusion() -> None:
    """detail 写清限制种类、选中模式、为什么排除自动放行模式。"""
    mode, is_default, detail = gated_permission_request(
        "claude",
        "bypassPermissions",
        True,
        ["default", "acceptEdits", "plan", "auto"],
        local_tools_allowed=False,
        allow_web=True,
    )
    assert (mode, is_default) == ("default", False)
    assert "本地工具已禁用" in detail
    assert "default" in detail
    assert "acceptEdits" in detail and "auto" in detail  # 排除理由点名模式
    assert "request_permission" in detail
    # codex 仅禁网：workspace-write
    mode, _, detail = gated_permission_request(
        "codex",
        "agent-full-access",
        True,
        ["read-only", "workspace-write", "agent"],
        local_tools_allowed=True,
        allow_web=False,
    )
    assert mode == "workspace-write"
    assert "出网已关闭" in detail and "agent" in detail


async def test_gate_compatible_empty_set_fails_closed() -> None:
    """允许集为空 → PermissionGateUnavailable（fail-closed 照旧）。"""
    with pytest.raises(PermissionGateUnavailable):
        gated_permission_request(
            "claude",
            "bypassPermissions",
            True,
            ["acceptEdits", "auto"],
            local_tools_allowed=False,
            allow_web=True,
        )
    with pytest.raises(PermissionGateUnavailable):
        gated_permission_request(
            "codex",
            "agent-full-access",
            True,
            ["agent"],
            local_tools_allowed=False,
            allow_web=True,
        )
    # 无限制时不触发闸
    mode, is_default, detail = gated_permission_request(
        "claude",
        "bypassPermissions",
        True,
        ["bypassPermissions"],
        local_tools_allowed=True,
        allow_web=True,
    )
    assert (mode, is_default, detail) == ("bypassPermissions", True, "")


async def test_gate_compatible_explicit_request_modes_downgraded_or_allowed() -> None:
    """限制轮里任何请求模式都按闸兼容集合裁决，而不是只盯 full（P1 R1 N-2）。"""
    claude_modes = ["default", "acceptEdits", "auto", "plan"]
    codex_modes = ["read-only", "workspace-write", "agent"]
    # 显式自动放行模式在限制轮同样必须降档，而不是原样放行
    for requested in ("acceptEdits", "auto"):
        mode, is_default, detail = gated_permission_request(
            "claude",
            requested,
            False,
            claude_modes,
            local_tools_allowed=False,
            allow_web=True,
        )
        assert (mode, is_default) == ("default", False)
        assert f"'{requested}'" in detail
        assert "工具闸无法执行" in detail
    # 只有自动放行模式可选 → 显式请求也 fail-closed
    for requested in ("acceptEdits", "auto"):
        with pytest.raises(PermissionGateUnavailable) as excinfo:
            gated_permission_request(
                "claude",
                requested,
                False,
                ["acceptEdits", "auto"],
                local_tools_allowed=False,
                allow_web=True,
            )
        assert f"'{requested}'" in str(excinfo.value)
        assert "fail-closed" in str(excinfo.value)
    # codex：显式 agent / workspace-write 在本地工具全禁时只能落到 read-only
    for requested in ("agent", "workspace-write"):
        mode, is_default, detail = gated_permission_request(
            "codex",
            requested,
            False,
            codex_modes,
            local_tools_allowed=False,
            allow_web=True,
        )
        assert (mode, is_default) == ("read-only", False)
        assert f"'{requested}'" in detail
    # codex：仅禁网时显式 agent 降到 workspace-write
    mode, is_default, detail = gated_permission_request(
        "codex",
        "agent",
        False,
        codex_modes,
        local_tools_allowed=True,
        allow_web=False,
    )
    assert (mode, is_default) == ("workspace-write", False)
    assert "'agent'" in detail
    # claude 显式 plan 已不在兼容集：降到 default；无 default 可降则 fail-closed
    mode, is_default, detail = gated_permission_request(
        "claude",
        "plan",
        False,
        claude_modes,
        local_tools_allowed=True,
        allow_web=False,
    )
    assert (mode, is_default) == ("default", False)
    assert "'plan'" in detail
    with pytest.raises(PermissionGateUnavailable):
        gated_permission_request(
            "claude",
            "plan",
            False,
            ["plan", "acceptEdits", "auto"],
            local_tools_allowed=True,
            allow_web=False,
        )
    # 默认 full 请求也只认闸兼容集合：只广告 plan 的 adapter 不再被选中
    with pytest.raises(PermissionGateUnavailable):
        gated_permission_request(
            "claude",
            "bypassPermissions",
            True,
            ["plan", "acceptEdits", "auto"],
            local_tools_allowed=False,
            allow_web=True,
        )
    # 本来就是闸兼容模式的显式请求原样返回，说明为空（不算降级）
    assert gated_permission_request(
        "claude",
        "default",
        False,
        claude_modes,
        local_tools_allowed=False,
        allow_web=False,
    ) == ("default", False, "")
    assert gated_permission_request(
        "codex",
        "read-only",
        False,
        codex_modes,
        local_tools_allowed=False,
        allow_web=True,
    ) == ("read-only", False, "")
    assert gated_permission_request(
        "codex",
        "read-only",
        False,
        codex_modes,
        local_tools_allowed=True,
        allow_web=False,
    ) == ("read-only", False, "")
    # 无限制轮：显式任何模式都原样放行
    for cli, requested, available in (
        ("claude", "acceptEdits", claude_modes),
        ("claude", "auto", claude_modes),
        ("claude", "bypassPermissions", claude_modes),
        ("codex", "agent", codex_modes),
        ("codex", "agent-full-access", codex_modes),
    ):
        assert gated_permission_request(
            cli,
            requested,
            False,
            available,
            local_tools_allowed=True,
            allow_web=True,
        ) == (requested, False, "")


def test_gate_compatible_table_covers_every_restriction_kind() -> None:
    """表完整性守卫：每个 provider 必须覆盖 `_gate_restriction_kinds` 能产出的全部种类。

    缺一个种类键过去会在求交时抛 `KeyError`（未分类异常冲出整轮），绕过
    `permission_gate_unavailable` 这条 fail-closed 出口；先把这种漏键钉在测试里红。
    """
    produced = {
        _gate_restriction_kinds(local_tools_allowed=local_tools_allowed, allow_web=allow_web)
        for local_tools_allowed in (True, False)
        for allow_web in (True, False)
    }
    needed = {kind for kinds in produced for kind in kinds}
    assert needed == {"local_tools", "web"}
    for provider, by_kind in GATE_COMPATIBLE_PERMISSION_MODES.items():
        missing = needed - set(by_kind)
        assert not missing, f"provider {provider!r} 缺限制种类键 {sorted(missing)}"


async def test_gate_missing_restriction_kind_fails_closed_instead_of_key_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """provider 条目少一个种类键 → 按空集 fail-closed，不把 KeyError 抛给整轮（追加 A）。"""
    monkeypatch.setitem(
        GATE_COMPATIBLE_PERMISSION_MODES,
        "weird",
        {"local_tools": frozenset({"safe"})},
    )
    with pytest.raises(PermissionGateUnavailable) as excinfo:
        gated_permission_request(
            "weird", "safe", False, ["safe"], local_tools_allowed=True, allow_web=False
        )
    assert "fail-closed" in str(excinfo.value)
    assert restricted_permission_mode(
        "weird", ["safe"], local_tools_allowed=True, allow_web=False
    ) == ""


async def test_gate_compatible_unknown_provider_fails_closed_when_restricted() -> None:
    """没有闸兼容表条目的 provider：受限轮 fail-closed，无限制轮原样放行（P2-1）。"""
    # 只判「不是 full」会把这个 provider 的受限轮直接放过去：表里没有条目，
    # 谁也不知道 'plan' 会不会发 session/request_permission，工具闸形同虚设。
    for kwargs in (
        {"local_tools_allowed": False, "allow_web": True},
        {"local_tools_allowed": True, "allow_web": False},
        {"local_tools_allowed": False, "allow_web": False},
    ):
        with pytest.raises(PermissionGateUnavailable) as excinfo:
            gated_permission_request(
                "qoder", "plan", False, ["plan", "default"], **kwargs
            )
        message = str(excinfo.value)
        assert "无闸兼容模式表条目" in message
        assert "'qoder'" in message
        assert "受限轮不启动" in message
        assert "fail-closed" in message
    # 空 provider 同样按无条目处理（不猜测它是哪一家）
    with pytest.raises(PermissionGateUnavailable):
        gated_permission_request(
            "", "plan", False, ["plan"], local_tools_allowed=False, allow_web=True
        )
    # DSH 这类「本来没有模式概念」的 provider 不在闸这里换错误码：
    # 交给调用方的「adapter 是否广告该模式」判定（见 test_run_acp_unadvertised_permission_mode_fails_closed）
    assert gated_permission_request(
        "dsh", "plan", False, [], local_tools_allowed=False, allow_web=True
    ) == ("plan", False, "")
    # …但如果 adapter 真的广告了模式（available 非空），mode 语义不明，受限轮同样 fail-closed
    # （这是 R5-1 指出此前没被测的那一侧：不能把「无表条目例外」当成 DSH 带模式的放行条）
    with pytest.raises(PermissionGateUnavailable) as excinfo:
        gated_permission_request(
            "dsh", "plan", False, ["plan"], local_tools_allowed=False, allow_web=True
        )
    assert "无闸兼容模式表条目" in str(excinfo.value)
    assert "'dsh'" in str(excinfo.value)
    # 无限制轮不触发闸：原样返回，不改变既有行为
    assert gated_permission_request(
        "qoder", "plan", False, ["plan"], local_tools_allowed=True, allow_web=True
    ) == ("plan", False, "")


async def test_gate_detail_only_names_the_requested_provider_modes() -> None:
    """降级说明按 cli 与实际请求模式给理由，不混写两家机制（R4-2）。"""
    mode, _, detail = gated_permission_request(
        "claude",
        "plan",
        False,
        ["default", "plan", "acceptEdits", "auto"],
        local_tools_allowed=True,
        allow_web=False,
    )
    assert mode == "default"
    # claude 的理由只谈 claude：plan 未实测，不是「自动放行」
    assert "'plan'" in detail
    assert "未实测" in detail
    assert "codex" not in detail
    # 目标模式的依据只写到实测那层配置，并点名未取证项（追加 B）
    assert "defaultMode=manual" in detail
    assert "未取证" in detail
    # codex：降到 read-only 时不得断言「逐请求审批」，只说 allow_once 与沙箱兜底
    mode, _, detail = gated_permission_request(
        "codex",
        "agent",
        False,
        ["read-only", "workspace-write", "agent"],
        local_tools_allowed=False,
        allow_web=True,
    )
    assert mode == "read-only"
    assert "claude" not in detail
    assert "acceptEdits" not in detail
    assert "未实测" in detail
    assert "allow_once" in detail


async def test_run_acp_restricted_unknown_provider_fails_closed(tmp_path: Path) -> None:
    """legacy 端到端：未知 provider 的受限轮不得带未经探针的模式启动（P2-1）。"""
    script, _ = _write_mode_script(tmp_path, "unknown_provider_restricted.py", ["default", "plan"])
    result = await run_acp_streaming(
        cli="qoder",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        permission_mode="plan",
        allow_web=False,
    )
    assert result.ok is False
    assert result.error_code == "permission_gate_unavailable"
    assert result.permission_mode_requested == "plan"
    assert result.permission_mode == ""
    assert result.prompt_started is False
    assert "无闸兼容模式表条目" in result.stderr
    # fail-closed 后本轮新建的会话不得再上报（同 N-3 口径）
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""


async def test_run_acp_unrestricted_unknown_provider_keeps_explicit_mode(
    tmp_path: Path,
) -> None:
    """无限制轮不受闸表影响：未知 provider 的显式模式仍按原契约应用。"""
    script, _ = _write_mode_script(tmp_path, "unknown_provider_open.py", ["default", "plan"])
    result = await run_acp_streaming(
        cli="qoder",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        permission_mode="plan",
        allow_web=True,
    )
    assert result.ok, result.stderr
    assert result.permission_mode == "plan"
    assert result.permission_mode_status == "in_effect"


async def test_run_acp_dsh_explicit_mode_with_advertised_modes_fails_closed(
    tmp_path: Path,
) -> None:
    """DSH + 显式模式 + adapter 真的广告了模式：受限轮 fail-closed（R5-1 归属修正后的那一侧）。"""
    script, _ = _write_mode_script(tmp_path, "dsh_advertised_modes.py", ["plan", "default"])
    result = await run_acp_streaming(
        cli="dsh",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        permission_mode="plan",
        allow_web=False,
    )
    assert result.ok is False
    assert result.error_code == "permission_gate_unavailable"
    assert result.prompt_started is False
    assert result.session_created is False
    assert "无闸兼容模式表条目" in result.stderr


async def test_run_acp_process_exit_before_prompt_does_not_report_session(
    tmp_path: Path,
) -> None:
    """建会话后 adapter 进程退出：本轮会话号随进程一起没了，不得再上报（P2-2 legacy 对齐）。"""
    script = tmp_path / "exit_after_new.py"
    script.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    msg=json.loads(raw); m=msg.get('method'); mid=msg.get('id')\n"
        "    if m=='initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'authMethods':[],"
        "'agentCapabilities':{'sessionCapabilities':{'close':{}}}}}),flush=True)\n"
        "    elif m=='session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'s-dead','modes':{\n"
        "          'currentModeId':'bypassPermissions','availableModes':[{'id':'bypassPermissions'}]}}}),flush=True)\n"
        "        sys.exit(0)\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        allow_web=True,
    )
    assert result.ok is False
    assert result.error_code == "crash"
    assert result.prompt_started is False
    assert result.session_created is False
    assert result.session_id == ""
    assert result.active_session_id == ""


async def test_run_acp_gate_fail_without_close_capability_sends_cancel_only(
    tmp_path: Path,
) -> None:
    """adapter 没广告 `session/close`：清理只发 `session/cancel`，不发 close（文档边界）。"""
    calls = tmp_path / "calls-no-close.log"
    script, _ = _write_mode_script(
        tmp_path,
        "accept_only_no_close.py",
        ["acceptEdits", "auto"],
        calls=calls,
        advertise_close=False,
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        allow_web=False,
    )
    assert result.ok is False
    assert result.error_code == "permission_gate_unavailable"
    assert result.session_created is False
    assert result.active_session_id == ""
    logged = calls.read_text(encoding="utf-8").split()
    assert "session/cancel" in logged
    assert "session/close" not in logged
    assert "session/prompt" not in logged


async def test_run_acp_restricted_claude_only_accept_edits_fails_closed(
    tmp_path: Path,
) -> None:
    """claude 广告 acceptEdits/auto 两种自动放行模式 → 闸无兼容模式，fail-closed。"""
    script, _ = _write_mode_script(tmp_path, "accept_edits_only.py", ["acceptEdits", "auto"])
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        allow_web=False,
    )
    assert result.ok is False
    assert result.error_code == "permission_gate_unavailable"
    assert result.prompt_started is False
    assert "fail-closed" in result.stderr


async def test_run_acp_restricted_claude_local_tools_only_accept_edits_fails_closed(
    tmp_path: Path,
) -> None:
    """本地工具全禁 + 只广告 acceptEdits → 同样 fail-closed。"""
    script, _ = _write_mode_script(tmp_path, "accept_edits_only_tools.py", ["acceptEdits"])
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        local_tools_allowed=False,
        allow_web=True,
    )
    assert result.ok is False
    assert result.error_code == "permission_gate_unavailable"


async def test_run_acp_restricted_claude_picks_default_over_accept_edits(
    tmp_path: Path,
) -> None:
    """广告 default+acceptEdits：闸必须选 default（acceptEdits 静默放行文件编辑）。"""
    script, _ = _write_mode_script(tmp_path, "default_plus_accept.py", ["default", "acceptEdits"])
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        allow_web=False,
    )
    assert result.ok, result.stderr
    assert result.permission_mode == "default"
    assert result.permission_mode_requested == "default"
    assert result.permission_mode_status == "partial"
    assert "acceptEdits" in result.permission_mode_detail


async def test_run_acp_restricted_codex_local_tools_disabled_picks_read_only(
    tmp_path: Path,
) -> None:
    """codex 广告 agent+workspace-write+read-only：本地工具全禁只允许 read-only。"""
    script, _ = _write_mode_script(
        tmp_path,
        "codex_modes_all.py",
        ["read-only", "workspace-write", "agent", "agent-full-access"],
    )
    result = await run_acp_streaming(
        cli="codex",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        local_tools_allowed=False,
        allow_web=True,
    )
    assert result.ok, result.stderr
    assert result.permission_mode == "read-only"
    assert result.permission_mode_requested == "read-only"
    assert "本地工具已禁用" in result.permission_mode_detail


async def test_run_acp_restricted_codex_web_only_picks_workspace_write(
    tmp_path: Path,
) -> None:
    """仅禁网：workspace-write（工作区内可写、工作区外/联网逐请求审批）。"""
    script, _ = _write_mode_script(
        tmp_path,
        "codex_modes_all2.py",
        ["read-only", "workspace-write", "agent", "agent-full-access"],
    )
    result = await run_acp_streaming(
        cli="codex",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        local_tools_allowed=True,
        allow_web=False,
    )
    assert result.ok, result.stderr
    assert result.permission_mode == "workspace-write"
    assert result.permission_mode_requested == "workspace-write"


async def test_run_acp_restricted_codex_local_tools_disabled_agent_only_fails_closed(
    tmp_path: Path,
) -> None:
    """codex 只广告 agent（自动审查）：本地工具全禁时无兼容模式，fail-closed。"""
    script, _ = _write_mode_script(tmp_path, "codex_agent_only.py", ["agent"])
    result = await run_acp_streaming(
        cli="codex",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        local_tools_allowed=False,
        allow_web=True,
    )
    assert result.ok is False
    assert result.error_code == "permission_gate_unavailable"


async def test_run_acp_restricted_claude_plan_only_advertised_fails_closed(
    tmp_path: Path,
) -> None:
    """claude 只广告 plan + 自动放行模式：plan 不在兼容集，受限轮 fail-closed（P3 R1 N-4）。"""
    script, _ = _write_mode_script(
        tmp_path, "plan_no_default.py", ["plan", "acceptEdits", "auto"]
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        allow_web=False,
    )
    assert result.ok is False
    assert result.error_code == "permission_gate_unavailable"
    assert result.prompt_started is False
    assert "fail-closed" in result.stderr


async def test_run_acp_restricted_claude_picks_default_when_plan_advertised(
    tmp_path: Path,
) -> None:
    """广告 default+plan+acceptEdits+auto：受限轮仍必须选 default，不是 plan。"""
    script, _ = _write_mode_script(
        tmp_path, "default_plan_auto.py", ["default", "plan", "acceptEdits", "auto"]
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        allow_web=False,
    )
    assert result.ok, result.stderr
    assert result.permission_mode == "default"
    assert result.permission_mode_requested == "default"
    assert result.permission_mode_status == "partial"


@pytest.mark.parametrize(
    ("cli", "modes", "requested", "local_tools_allowed", "allow_web", "expected_mode"),
    [
        (
            "claude",
            ["default", "acceptEdits", "auto", "plan"],
            "acceptEdits",
            False,
            True,
            "default",
        ),
        (
            "claude",
            ["default", "acceptEdits", "auto", "plan"],
            "auto",
            False,
            True,
            "default",
        ),
        (
            "codex",
            ["read-only", "workspace-write", "agent"],
            "agent",
            False,
            True,
            "read-only",
        ),
        (
            "codex",
            ["read-only", "workspace-write", "agent"],
            "workspace-write",
            False,
            True,
            "read-only",
        ),
        (
            "codex",
            ["read-only", "workspace-write", "agent"],
            "agent",
            True,
            False,
            "workspace-write",
        ),
    ],
)
async def test_run_acp_restricted_explicit_auto_mode_downgraded(
    tmp_path: Path,
    cli: str,
    modes: list[str],
    requested: str,
    local_tools_allowed: bool,
    allow_web: bool,
    expected_mode: str,
) -> None:
    """显式自动放行模式在限制轮同样降档到闸兼容模式（P1 R1 N-2，legacy 路径）。"""
    script, _ = _write_mode_script(
        tmp_path, f"explicit_auto_{cli}_{requested}.py", modes
    )
    result = await run_acp_streaming(
        cli=cli,
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        permission_mode=requested,
        permission_mode_default=False,
        local_tools_allowed=local_tools_allowed,
        allow_web=allow_web,
    )
    assert result.ok, result.stderr
    assert result.permission_mode == expected_mode
    assert result.permission_mode_requested == expected_mode
    assert result.permission_mode_status == "partial"
    assert f"'{requested}'" in result.permission_mode_detail


@pytest.mark.parametrize(
    ("cli", "modes", "requested", "local_tools_allowed", "allow_web"),
    [
        ("claude", ["acceptEdits", "auto"], "acceptEdits", False, True),
        ("claude", ["acceptEdits", "auto"], "auto", True, False),
        ("codex", ["agent"], "agent", False, True),
    ],
)
async def test_run_acp_restricted_explicit_auto_mode_only_advertised_fails_closed(
    tmp_path: Path,
    cli: str,
    modes: list[str],
    requested: str,
    local_tools_allowed: bool,
    allow_web: bool,
) -> None:
    """显式自动放行模式且没有闸兼容模式可选 → fail-closed，不发 prompt。"""
    script, _ = _write_mode_script(
        tmp_path, f"explicit_fail_{cli}_{requested}.py", modes
    )
    result = await run_acp_streaming(
        cli=cli,
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        permission_mode=requested,
        permission_mode_default=False,
        local_tools_allowed=local_tools_allowed,
        allow_web=allow_web,
    )
    assert result.ok is False
    assert result.error_code == "permission_gate_unavailable"
    assert result.prompt_started is False
    assert f"'{requested}'" in result.stderr
    assert "fail-closed" in result.stderr


@pytest.mark.parametrize(
    ("cli", "modes", "requested", "local_tools_allowed", "allow_web"),
    [
        ("claude", ["default", "acceptEdits", "auto"], "default", False, False),
        ("claude", ["default", "acceptEdits", "auto"], "default", True, False),
        ("codex", ["read-only", "workspace-write", "agent"], "read-only", False, True),
        ("codex", ["read-only", "workspace-write", "agent"], "read-only", True, False),
    ],
)
async def test_run_acp_restricted_explicit_gate_compatible_mode_unchanged(
    tmp_path: Path,
    cli: str,
    modes: list[str],
    requested: str,
    local_tools_allowed: bool,
    allow_web: bool,
) -> None:
    """显式闸兼容模式（claude default / codex read-only）原样放行，status 不是 partial。"""
    script, _ = _write_mode_script(
        tmp_path, f"explicit_ok_{cli}_{local_tools_allowed}_{allow_web}.py", modes
    )
    result = await run_acp_streaming(
        cli=cli,
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        permission_mode=requested,
        permission_mode_default=False,
        local_tools_allowed=local_tools_allowed,
        allow_web=allow_web,
    )
    assert result.ok, result.stderr
    assert result.permission_mode == requested
    assert result.permission_mode_requested == requested
    assert result.permission_mode_status == "in_effect"
    assert result.permission_mode_detail == ""


@pytest.mark.parametrize(
    ("cli", "modes", "requested"),
    [
        ("claude", ["default", "acceptEdits", "auto"], "acceptEdits"),
        ("claude", ["default", "acceptEdits", "auto"], "auto"),
        ("codex", ["read-only", "workspace-write", "agent"], "agent"),
    ],
)
async def test_run_acp_unrestricted_explicit_auto_mode_allowed(
    tmp_path: Path,
    cli: str,
    modes: list[str],
    requested: str,
) -> None:
    """无限制轮：显式自动放行模式（acceptEdits/auto/agent）原样生效。"""
    script, _ = _write_mode_script(
        tmp_path, f"unrestricted_{cli}_{requested}.py", modes
    )
    result = await run_acp_streaming(
        cli=cli,
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        permission_mode=requested,
        permission_mode_default=False,
        local_tools_allowed=True,
        allow_web=True,
    )
    assert result.ok, result.stderr
    assert result.permission_mode == requested
    assert result.permission_mode_requested == requested
    assert result.permission_mode_status == "in_effect"
    assert result.permission_mode_detail == ""


async def test_run_acp_restricted_fails_closed_closes_created_session(
    tmp_path: Path,
) -> None:
    """fail-closed 留下已建会话的回归：gate 失败必须 close/cancel 刚建的会话。

    `session/new` 先于闸（availableModes 只有建会话才知道），失败路径不能
    在 adapter 侧堆积空会话，本轮也必须明确失败、不发 prompt。
    """
    calls = tmp_path / "calls.txt"
    script, _ = _write_mode_script(
        tmp_path, "full_only_calls.py", ["bypassPermissions"], calls
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        allow_web=False,
    )
    assert result.ok is False
    assert result.error_code == "permission_gate_unavailable"
    assert result.prompt_started is False
    lines = calls.read_text(encoding="utf-8").splitlines()
    assert "session/close" in lines
    assert "session/prompt" not in lines


async def test_fail_closed_permission_fields_match_between_native_and_legacy(
    tmp_path: Path,
) -> None:
    """fail-closed 上报字段统一：请求值=原始 full，生效值空（没有发出 set_mode）。"""
    script, _ = _write_mode_script(tmp_path, "full_only_parity.py", ["bypassPermissions"])
    command = (sys.executable, str(script))
    legacy = await run_acp_streaming(
        cli="claude",
        command=command,
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        allow_web=False,
    )
    try:
        native = await run_native_acp_streaming(
            cli="claude",
            command=command,
            prompt="hi",
            cwd=tmp_path,
            timeout=10,
            allow_web=False,
        )
    finally:
        await close_native_acp_runtimes()
    assert legacy.ok is False and native.ok is False
    assert legacy.error_code == "permission_gate_unavailable"
    assert native.error_code == "permission_gate_unavailable"
    assert legacy.permission_mode_requested == "bypassPermissions"
    assert native.permission_mode_requested == "bypassPermissions"
    assert legacy.permission_mode == ""
    assert native.permission_mode == ""
    assert legacy.prompt_started is False and native.prompt_started is False
    # N-3：被丢弃的新会话不得再作为本轮会话上报（session_created/session_id/active）
    assert legacy.session_created is False
    assert native.session_created is False
    assert legacy.session_id == ""
    assert native.session_id == ""
    assert legacy.active_session_id == ""
    assert native.active_session_id == ""


async def test_run_acp_dsh_no_modes_is_partial_not_fake_full(tmp_path: Path) -> None:
    script = tmp_path / "dsh_no_modes.py"
    script.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    msg=json.loads(raw); m=msg.get('method'); mid=msg.get('id')\n"
        "    if m=='initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'authMethods':[]}}),flush=True)\n"
        "    elif m=='session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'s'}}),flush=True)\n"
        "    elif m=='session/prompt':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}}),flush=True)\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="dsh",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
    )
    assert result.ok, result.stderr
    assert result.permission_mode == ""
    assert result.permission_mode_status == "partial"
    assert "逐请求" in result.permission_mode_detail or "request_permission" in result.permission_mode_detail


def test_permission_outcome_prefers_widest_explicit_allow() -> None:
    params = {
        "toolCall": {"toolCallId": "t", "title": "bash", "kind": "other"},
        "options": [
            {"optionId": "once", "kind": "allow-once"},
            {"optionId": "always", "kind": "allow_always"},
            {"optionId": "no", "kind": "reject-once"},
        ],
    }
    # 只有真实 full 模式 / DSH 无模式逐请求策略才允许持久 allow_always。
    assert permission_outcome(
        params, cli="claude", permission_mode="bypassPermissions"
    ) == {"outcome": {"outcome": "selected", "optionId": "always"}}
    assert permission_outcome(
        params, cli="codex", permission_mode="agent-full-access"
    ) == {"outcome": {"outcome": "selected", "optionId": "always"}}
    assert permission_outcome(params, cli="dsh", permission_mode="") == {
        "outcome": {"outcome": "selected", "optionId": "always"}
    }
    # 受限模式（Claude default/plan/acceptEdits/auto、Codex 其余）只能 allow_once。
    for cli, mode in (
        ("claude", "default"),
        ("claude", "plan"),
        ("claude", "acceptEdits"),
        ("claude", "auto"),
        ("codex", "agent"),
        ("codex", "workspace-write"),
        ("codex", "read-only"),
    ):
        assert permission_outcome(params, cli=cli, permission_mode=mode) == {
            "outcome": {"outcome": "selected", "optionId": "once"}
        }, (cli, mode)
    # provider/mode 不明或 DSH 带 mode：fail-closed（若广告 reject 则选拒绝）。
    for cli, mode in (
        ("", ""),
        ("unknown", "default"),
        ("claude", ""),
        ("claude", "bogus"),
        ("codex", ""),
        ("dsh", "default"),
    ):
        assert permission_outcome(params, cli=cli, permission_mode=mode) == {
            "outcome": {"outcome": "selected", "optionId": "no"}
        }, (cli, mode)
    # 没有明确 allow 选项：不伪造允许，取消。
    assert permission_outcome(
        {"toolCall": params["toolCall"], "options": [{"optionId": "no", "kind": "reject_once"}]},
        cli="claude",
        permission_mode="bypassPermissions",
    ) == {"outcome": {"outcome": "cancelled"}}
    # 受限模式如果 adapter 只广告 allow_always：不能升级成持久授权，取消。
    assert permission_outcome(
        {
            "toolCall": params["toolCall"],
            "options": [{"optionId": "always", "kind": "allow_always"}],
        },
        cli="claude",
        permission_mode="default",
    ) == {"outcome": {"outcome": "cancelled"}}


def test_classify_error_quota_does_not_become_auth_or_rate_limit() -> None:
    assert classify_error("Internal error: turn failed: Insufficient Balance") == "quota"
    assert classify_error("quota exceeded for this billing period") == "quota"


def test_classify_error_explicit_session_gone_is_distinct_from_quota_and_rate_limit() -> None:
    """只有明确「会话不存在/不可恢复」才归类 session_gone 供清映射（item 541）。"""
    assert classify_error("JSON-RPC error -32000: session not found") == "session_gone"
    assert classify_error("unknown session id sess-1") == "session_gone"
    assert classify_error("会话不存在或已过期") == "session_gone"
    # 通用 provider 错误不能误判为 session_gone（否则会丢 ACP 会话映射）
    assert classify_error("rate limit exceeded, retry later") == "rate_limit"
    assert classify_error("Unauthorized: invalid api key") == "auth"
    assert classify_error("request timed out") == "timeout"
    assert classify_error("unexpected ACP protocol error") == "protocol"


def test_dsh_auto_uses_official_acp_and_never_falls_back_to_cli() -> None:
    """DSH 只能走官方 ACP（dsh --profile acp）：auto 探测到即选，缺 adapter 明确报错。"""
    from app.agent.listener.runner import PRESETS
    from app.agent.listener.transport import FailedTransport, select_transport

    called: list[str] = []

    def detect(cli: str, *, configured: str = ""):
        called.append(cli)
        return {"available": True, "path": "/fake/dsh", "reason": "", "source": "PATH"}

    selected = select_transport(
        "dsh", PRESETS["dsh"], configured="auto", detect=detect,
        dsh_overlay_resolver=lambda: None,
    )
    assert selected.transport.profile.is_acp
    assert not selected.transport.profile.is_cli
    assert selected.acp_command == "/fake/dsh --profile acp"
    assert called == ["dsh"]
    assert not selected.error and not selected.fallback_reason

    # 显式 native / acp 同样走官方入口，且都带 --profile acp
    explicit = select_transport(
        "dsh", PRESETS["dsh"], configured="native", detect=detect,
        dsh_overlay_resolver=lambda: None,
    )
    assert explicit.transport.profile.name == "native"
    assert explicit.acp_command == "/fake/dsh --profile acp"

    acp_selected = select_transport(
        "dsh", PRESETS["dsh"], configured="acp", detect=detect,
        dsh_overlay_resolver=lambda: None,
    )
    assert acp_selected.transport.profile.is_acp
    assert acp_selected.acp_command == "/fake/dsh --profile acp"

    # auto 探测不到 dsh：不降级 dsh -p，返回 FailedTransport，也不留 cli fallback
    missing = select_transport(
        "dsh",
        PRESETS["dsh"],
        configured="auto",
        detect=lambda cli, *, configured="": {
            "available": False,
            "path": "",
            "reason": "找不到 dsh 可执行文件（只支持官方 ACP）",
            "source": "",
        },
        dsh_overlay_resolver=lambda: None,
    )
    assert isinstance(missing.transport, FailedTransport)
    assert missing.error and "找不到 dsh" in missing.error
    assert missing.fallback_reason == ""
    assert missing._cli_fallback is None

    # 显式 transport=cli 对 DSH 直接拒绝（配置错误），不探测也不启动
    rejected = select_transport(
        "dsh", PRESETS["dsh"], configured="cli", detect=lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该探测")),
        dsh_overlay_resolver=lambda: None,
    )
    assert isinstance(rejected.transport, FailedTransport)
    assert "没有聊天 CLI 降级" in rejected.error

    with pytest.raises(ValueError, match="没有聊天 CLI 降级"):
        resolve_transport("dsh", configured="cli", env={})
    with pytest.raises(ValueError, match="没有聊天 CLI 降级"):
        resolve_transport("dsh", env={"ARENA_AGENT_TRANSPORT": "cli"})


async def test_select_transport_native_profile_never_uses_supplied_legacy_runner() -> None:
    from app.agent.listener.runner import PRESETS
    from app.agent.listener.transport import (
        ACP_PROFILE,
        NATIVE_PROFILE,
        AcpTransport,
        select_transport,
    )

    async def legacy_runner(**kwargs):
        raise AssertionError("legacy runner 不应被调用")

    async def custom_runner(**kwargs):
        raise AssertionError("仅用于身份断言")

    def detect(*args, **kwargs):
        return {"available": True, "path": "/fake/claude-agent-acp", "reason": "", "source": "PATH"}

    native = select_transport(
        "claude",
        PRESETS["claude"],
        configured="native",
        acp_runner=legacy_runner,
        detect=detect,
    )
    assert isinstance(native.transport, AcpTransport)
    assert native.transport.profile is NATIVE_PROFILE
    assert native.transport._runner.__name__ == "run_native_acp_streaming"

    direct = AcpTransport(
        cli="claude", command="/fake/claude-agent-acp", runner=legacy_runner, profile=NATIVE_PROFILE
    )
    assert direct.profile is NATIVE_PROFILE
    assert direct._runner.__name__ == "run_native_acp_streaming"

    legacy = select_transport(
        "claude",
        PRESETS["claude"],
        configured="acp",
        acp_runner=custom_runner,
        detect=detect,
    )
    assert legacy.transport.profile is ACP_PROFILE
    assert legacy.transport._runner is custom_runner

    default_runner = select_transport(
        "claude", PRESETS["claude"], configured="acp", detect=detect
    )
    assert default_runner.transport.profile is ACP_PROFILE
    assert default_runner.transport._runner is run_acp_streaming


async def test_run_acp_legacy_restricted_mode_selects_allow_once_not_always(
    tmp_path: Path,
) -> None:
    script = tmp_path / "restricted_acp.py"
    script.write_text(
        "import json, sys\n"
        "sid='s'; prompt_id=None\n"
        "modes={'currentModeId':'default','availableModes':[{'id':'default'},{'id':'bypassPermissions'}]}\n"
        "for raw in sys.stdin:\n"
        "    msg=json.loads(raw); m=msg.get('method'); mid=msg.get('id')\n"
        "    if m=='initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'authMethods':[]}}),flush=True)\n"
        "    elif m=='session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':sid,'modes':modes}}),flush=True)\n"
        "    elif m=='session/set_mode':\n"
        "        mode=msg['params']['modeId']\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'modes':{'currentModeId':mode,'availableModes':modes['availableModes']}}}),flush=True)\n"
        "    elif m=='session/prompt':\n"
        "        prompt_id=mid\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':9001,'method':'session/request_permission','params':{'sessionId':sid,'toolCall':{'toolCallId':'t','title':'bash','kind':'other'},'options':[{'optionId':'opt-always','kind':'allow_always'},{'optionId':'opt-once','kind':'allow_once'},{'optionId':'opt-deny','kind':'reject_once'}]}}),flush=True)\n"
        "    elif mid==9001:\n"
        "        text=json.dumps(msg.get('result'),ensure_ascii=False)\n"
        "        print(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':text}}}}),flush=True)\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':prompt_id,'result':{'stopReason':'end_turn'}}),flush=True)\n",
        encoding="utf-8",
    )

    restricted_texts: list[str] = []
    restricted = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        permission_mode="default",
        permission_mode_default=False,
        on_text=lambda text: _append(restricted_texts, text),
    )
    assert restricted.ok, restricted.stderr
    assert restricted.permission_mode == "default"
    assert "opt-once" in "".join(restricted_texts)
    assert "opt-always" not in "".join(restricted_texts)

    full_texts: list[str] = []
    full = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        permission_mode="bypassPermissions",
        permission_mode_default=True,
        allow_web=True,
        on_text=lambda text: _append(full_texts, text),
    )
    assert full.ok, full.stderr
    assert full.permission_mode == "bypassPermissions"
    assert "opt-always" in "".join(full_texts)


# ---------------------------------------------------------------- 会话通知（config/mode/commands）


def test_mapper_records_config_mode_and_commands_notifications_read_only() -> None:
    """config_option_update/current_mode_update 更新观测；commands 只读记录；未知通知安全忽略。"""
    from app.agent.listener.acp.transport import (
        ModelOverrideInvalid,
        validate_config_value,
    )

    mapper = AcpMapper("dsh")
    raw_options = [
        {
            "id": "model",
            "name": "Model",
            "category": "model",
            "type": "select",
            "currentValue": "m1",
            "options": [{"value": "m1", "name": "M1"}, {"value": "m2", "name": "M2"}],
        }
    ]
    assert mapper.map_update(_update("config_option_update", configOptions=raw_options)) == []
    assert mapper.last_config_updated is True and mapper.last_mode_updated is False
    assert mapper.config_options is not None and mapper.config_options[0]["currentValue"] == "m1"

    # 第二次通知覆盖状态；currentValue 变到 m2。
    raw_options[0]["currentValue"] = "m2"
    assert mapper.map_update(_update("config_option_update", configOptions=raw_options)) == []
    assert mapper.config_options[0]["currentValue"] == "m2"

    assert mapper.map_update(_update("current_mode_update", currentModeId=" plan ")) == []
    assert mapper.last_mode_updated is True and mapper.last_config_updated is False
    assert mapper.current_mode_id == "plan"

    # 空/非法 mode 与畸形 config 不更新状态，也不抛异常。
    assert mapper.map_update(_update("current_mode_update", currentModeId=" ")) == []
    assert mapper.last_mode_updated is False and mapper.current_mode_id == "plan"
    assert mapper.map_update(_update("config_option_update", configOptions="not-a-list")) == []
    assert mapper.last_config_updated is False and mapper.config_options[0]["currentValue"] == "m2"

    # available_commands_update 只读记录 name/description（不启停本地工具/skills）。
    assert mapper.map_update(
        _update(
            "available_commands_update",
            availableCommands=[
                {"name": " review ", "description": " Review code "},
                {"name": "", "description": "ignored"},
                {"description": "no-name"},
                "junk",
            ],
        )
    ) == []
    assert mapper.last_commands_updated is True
    assert mapper.available_commands == [{"name": "review", "description": "Review code"}]

    # 未知通知安全忽略并清掉上一通知的标记。
    assert mapper.map_update(_update("some_future_update", payload={"x": 1})) == []
    assert mapper.last_config_updated is False
    assert mapper.last_mode_updated is False and mapper.last_commands_updated is False

    # 模型覆盖失效：专用错误码 + 可操作中文提示；其他 config id 仍按原协议错误。
    with pytest.raises(ModelOverrideInvalid) as missing:
        validate_config_value(mapper.config_options or [], "model", "gone")
    assert missing.value.code == "model_override_invalid"
    assert "当前模型覆盖已失效，请在模型选择器重选或恢复跟随本地默认" in str(missing.value)
    with pytest.raises(ModelOverrideInvalid):
        validate_config_value([], "model", "m1")
    with pytest.raises(Exception) as other:
        validate_config_value(mapper.config_options or [], "reasoning_effort", "high")
    assert type(other.value).__name__ == "AcpProtocolError"
    assert "adapter 未广告 config option" in str(other.value)


def test_classify_error_stale_model_override_is_dedicated_code() -> None:
    from app.agent.domain.model_selection import (
        MODEL_OVERRIDE_INVALID_CODE,
        invalid_override_message,
    )

    assert classify_error(invalid_override_message()) == MODEL_OVERRIDE_INVALID_CODE
    assert classify_error(invalid_override_message("adapter 未广告 model")) == MODEL_OVERRIDE_INVALID_CODE
    assert classify_error("protocol error") == "protocol"


async def test_run_acp_config_option_update_persists_observation_without_changing_mode(
    tmp_path: Path,
) -> None:
    """fake adapter 在 prompt 中推 config_option_update/mode/commands：目录刷新、模式不越权。"""
    script = tmp_path / "fake_notify_acp.py"
    script.write_text(
        "import json, sys\n"
        "def send(obj): print(json.dumps(obj), flush=True)\n"
        "configs = [\n"
        " {'id':'model','name':'Model','category':'model','type':'select','currentValue':'m1',\n"
        "  'options':[{'value':'m1','name':'M1'},{'value':'m2','name':'M2'}]},\n"
        "]\n"
        "sid=''\n"
        "for raw in sys.stdin:\n"
        "    msg=json.loads(raw); m=msg.get('method'); mid=msg.get('id')\n"
        "    if m=='initialize':\n"
        "        send({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'authMethods':[],\n"
        "              'agentCapabilities':{'sessionCapabilities':{'resume':{}}}}})\n"
        "    elif m=='session/new':\n"
        "        sid='sess-notify'\n"
        "        send({'jsonrpc':'2.0','id':mid,'result':{'sessionId':sid,'configOptions':configs,\n"
        "              'modes':{'currentModeId':'default','availableModes':[{'id':'default'},{'id':'plan'}]}}})\n"
        "    elif m=='session/prompt':\n"
        "        configs[0]['currentValue']='m2'\n"
        "        send({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,\n"
        "              'update':{'sessionUpdate':'config_option_update','configOptions':configs}}})\n"
        "        send({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,\n"
        "              'update':{'sessionUpdate':'current_mode_update','currentModeId':'plan'}}})\n"
        "        send({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,\n"
        "              'update':{'sessionUpdate':'available_commands_update',\n"
        "                        'availableCommands':[{'name':'review','description':'Review'}]}}})\n"
        "        send({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,\n"
        "              'update':{'sessionUpdate':'future_unknown_update','x':1}}})\n"
        "        send({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,\n"
        "              'update':{'sessionUpdate':'agent_message_chunk',\n"
        "                        'content':{'type':'text','text':'ok'}}}})\n"
        "        send({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}})\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="dsh",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
    )
    assert result.ok, result.stderr
    assert result.config_options_observed is True
    by_id = {item["id"]: item for item in result.config_options}
    assert by_id["model"]["currentValue"] == "m2"
    # current_mode_update 只记录，不改本轮权限模式/可用模式。
    assert result.permission_mode == "default"
    assert result.available_permission_modes == ["default", "plan"]


async def test_run_acp_stale_model_override_fails_closed_with_actionable_error(
    tmp_path: Path,
) -> None:
    script = tmp_path / "fake_stale_model.py"
    calls = tmp_path / "calls.txt"
    script.write_text(
        "import json, sys\n"
        f"calls={str(calls)!r}\n"
        "def send(obj): print(json.dumps(obj), flush=True)\n"
        "for raw in sys.stdin:\n"
        "    msg=json.loads(raw); m=msg.get('method'); mid=msg.get('id')\n"
        "    if m:\n"
        "        with open(calls,'a',encoding='utf-8') as fh: fh.write(m+'\\n')\n"
        "    if m=='initialize':\n"
        "        send({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1,'authMethods':[],\n"
        "              'agentCapabilities':{'sessionCapabilities':{'resume':{}}}}})\n"
        "    elif m=='session/new':\n"
        "        send({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'s',\n"
        "              'configOptions':[{'id':'model','name':'Model','type':'select',\n"
        "              'currentValue':'m1','options':[{'value':'m1','name':'M1'}]}]}})\n"
        "    elif m=='session/prompt':\n"
        "        send({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}})\n",
        encoding="utf-8",
    )
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="hi",
        cwd=tmp_path,
        timeout=10,
        config_values={"model": "removed"},
    )
    assert result.ok is False
    assert result.error_code == "model_override_invalid"
    assert result.prompt_started is False
    assert "当前模型覆盖已失效，请在模型选择器重选或恢复跟随本地默认" in result.stderr
    assert "session/set_config_option" not in calls.read_text(encoding="utf-8").splitlines()
    assert "session/prompt" not in calls.read_text(encoding="utf-8").splitlines()
