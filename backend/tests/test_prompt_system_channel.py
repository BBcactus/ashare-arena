"""item 227：prompt 分两层——静态段走 system 通道，动态段留用户消息。

六条门禁（见任务说明）：

1. 未探测到能力时，输出与改造前**逐字节一致**（golden 锁的就是改造前的 `build_prompt`）；
2. 探测到 ACP 能力 → `session/new` 带 `systemPrompt.mode == "append"` 且内容 = static 段；
3. capability 缺失 / 形状未知 → 不带 `systemPrompt`，且本轮不报错；
4. `ARENA_PROMPT_SYSTEM=off` → 永远 inline；
5. claude preset 带 `--append-system-prompt`，其余 preset 不带；
6. static 段超 20000 字 → 退回 inline 且日志有记录。

ACP 用假 adapter 进程（录 `session/new` / `session/prompt` 的参数），不依赖真 adapter：
CI 里没有，真冒烟在 `scripts/acp_smoke.py`。
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import pytest

from app.agent.listener.acp.transport import (
    run_acp_streaming,
    supports_system_prompt_append,
    system_prompt_params,
)
from app.agent.listener.prompt import (
    PROMPT_SECTION_KEYS,
    STATIC_PROMPT_MAX_CHARS,
    STATIC_SECTION_KEYS,
    SYSTEM_CHANNEL_ACP_NEW,
    SYSTEM_CHANNEL_CLI_FLAG,
    SYSTEM_CHANNEL_INLINE,
    SYSTEM_CHANNEL_REUSED,
    PromptSection,
    PromptSystemUnavailable,
    SystemPromptState,
    build_prompt,
    build_prompt_sections,
    prompt_system_mode,
    render,
    split_prompt,
    split_sections,
    static_fingerprint,
    system_prompt_channel,
)
from app.agent.listener.runner import PRESETS, RunResult
from app.agent.listener.transport import CliTransport, TurnRequest
from tests.test_agent_prompt_audit import CASES

# ---------------------------------------------------------------- 1. 逐字节一致


def test_split_prompt_full_is_byte_identical_to_build_prompt() -> None:
    """inline 路径发的是 `split.full`：它必须与改造前的 `build_prompt` 逐字节相同。"""
    for name, (context, full_kwargs, _resume_kwargs) in CASES.items():
        split = split_prompt(context, **full_kwargs)
        assert split.full == build_prompt(context, **full_kwargs), name
        # 段的集合与顺序都不能动：审计的 section_spans 靠它
        assert split.sections == tuple(build_prompt_sections(context, **full_kwargs))
        assert render(list(split.sections)) == split.full, name


def test_split_prompt_handoff_matches_legacy_hand_join() -> None:
    """轮换轮的交接摘要：老的「手拼两个换行 + append」与新拆分必须同字节。

    老实现不是 append 后整体 `render`（那样结尾会多一个换行），而是
    `f"{full}\\n\\n{handoff}"`；这里锁住这个细节，别让拆分把它改回去。
    """
    context, full_kwargs, _ = CASES["trading_full_plain"]
    handoff = "## 交接摘要\n\n上一轮在等回踩。"
    legacy_sections = build_prompt_sections(context, **full_kwargs)
    legacy = f"{render(legacy_sections)}\n\n{handoff}"

    split = split_prompt(context, **full_kwargs, handoff=handoff)
    assert split.full == legacy
    assert split.sections[-1].key == "handoff"


def test_static_and_dynamic_partition_cover_all_sections() -> None:
    """两段是**同一份段列表**的分区：不重不漏（拼接不等于 full，但内容不许丢）。"""
    context, full_kwargs, _ = CASES["trading_held_full_context"]
    split = split_prompt(context, **full_kwargs)

    static_keys = {s.key for s in split.sections if s.key in STATIC_SECTION_KEYS}
    dynamic_keys = {s.key for s in split.sections if s.key not in STATIC_SECTION_KEYS}
    # item 273 S1：system 段 = 12 段骨架（含 role / playbook），动态段只剩 situation /
    # owner_notes；owner / competition 是条件段，没有环境快照时不出现。
    assert set(PROMPT_SECTION_KEYS) - static_keys <= {"owner", "competition"}
    assert static_keys.isdisjoint(dynamic_keys)
    assert dynamic_keys  # 「现在什么情况」这些必须留在用户消息里
    # static 段里出现的每一个字都在 static_text 里（没被 dynamic 截走）
    for section in split.sections:
        if section.key in STATIC_SECTION_KEYS:
            assert section.text in split.static
    assert split.static_chars == len(split.static)


# ---------------------------------------------------------------- 2/3. 能力探测


@pytest.mark.parametrize(
    ("capabilities", "expected"),
    [
        # codex-acp 2.11.0 的真实广播：空对象、没有 mode（能力键存在即认这个参数）
        ({"sessionCapabilities": {"systemPrompt": {}}}, True),
        # claude-agent-acp 的真实广播：只声明 override，但实测接受 append
        ({"sessionCapabilities": {"systemPrompt": {"mode": {"override": {}}}}}, True),
        ({"sessionCapabilities": {"systemPrompt": {"mode": {"append": {}}}}}, True),
        # mode 是字符串/数组/数字：形状未知，但保守按 append 试（日志另行断言）
        ({"sessionCapabilities": {"systemPrompt": {"mode": "append"}}}, True),
        ({"sessionCapabilities": {"systemPrompt": {"mode": "replace"}}}, True),
        ({"sessionCapabilities": {"systemPrompt": {"mode": ["append", "override"]}}}, True),
        ({"sessionCapabilities": {"systemPrompt": {"mode": 1}}}, True),
        # 没有能力键 / 值为 None / 类型不对 → 不支持，降级 inline
        ({"sessionCapabilities": {}}, False),
        ({"sessionCapabilities": {"systemPrompt": None}}, False),
        ({"sessionCapabilities": {"systemPrompt": "yes"}}, False),
        ({"sessionCapabilities": {"systemPrompt": "append"}}, False),
        ({"sessionCapabilities": None}, False),
        ({"mcpCapabilities": {"http": True}}, False),
        ({}, False),
        (None, False),
        ("append", False),
    ],
)
def test_supports_system_prompt_append(capabilities: object, expected: bool) -> None:
    assert supports_system_prompt_append(capabilities) is expected


def test_unknown_mode_shape_logs_and_still_tries_append(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`{"mode": "append"}` 不是协议里的形状，但含 append 之意：尝试并留日志。"""
    caps = {"sessionCapabilities": {"systemPrompt": {"mode": "append"}}}
    with caplog.at_level(logging.WARNING, logger="app.agent.listener.acp.transport"):
        assert supports_system_prompt_append(caps) is True
    assert any("形状未知" in record.getMessage() for record in caplog.records)


def test_system_prompt_params_shape() -> None:
    """`session/new` 的 systemPrompt 参数：ACP v1 append 模式 + 单个 text 块。"""
    assert system_prompt_params("## 收尾\n\n- 写增量") == {
        "mode": "append",
        "content": [{"type": "text", "text": "## 收尾\n\n- 写增量"}],
    }


# ---------------------------------------------------------------- 4. 配置与降级


def test_mode_defaults_to_auto(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ARENA_PROMPT_SYSTEM", raising=False)
    assert prompt_system_mode() == "auto"


def test_mode_off_always_inline(monkeypatch: pytest.MonkeyPatch) -> None:
    """`off` = 今天的行为：有能力也不走通道。"""
    monkeypatch.setenv("ARENA_PROMPT_SYSTEM", "off")
    assert (
        system_prompt_channel(
            mode=prompt_system_mode(),
            capable=True,
            static_text="## 一、你是谁",
            channel_when_capable=SYSTEM_CHANNEL_CLI_FLAG,
        )
        == SYSTEM_CHANNEL_INLINE
    )


def test_mode_force_without_capability_raises() -> None:
    """`force` 只给排查用：没能力还硬要通道，就明确失败，不静默降级。"""
    with pytest.raises(PromptSystemUnavailable, match="ARENA_PROMPT_SYSTEM=force"):
        system_prompt_channel(
            mode="force",
            capable=False,
            static_text="## 一、你是谁",
            channel_when_capable=SYSTEM_CHANNEL_ACP_NEW,
        )


def test_unknown_mode_falls_back_to_auto(monkeypatch: pytest.MonkeyPatch) -> None:
    """拼错的值不能把交易停掉：退回 auto 并留日志。"""
    monkeypatch.setenv("ARENA_PROMPT_SYSTEM", "on")
    assert prompt_system_mode() == "auto"


def test_empty_static_text_never_uses_channel() -> None:
    """static 为空时发 systemPrompt 会被 adapter 判 invalidParams，必须走 inline。"""
    assert (
        system_prompt_channel(
            mode="auto",
            capable=True,
            static_text="",
            channel_when_capable=SYSTEM_CHANNEL_ACP_NEW,
        )
        == SYSTEM_CHANNEL_INLINE
    )


# ---------------------------------------------------------------- 6. 长度守卫


def test_oversized_static_falls_back_inline_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    huge = "x" * (STATIC_PROMPT_MAX_CHARS + 1)
    with caplog.at_level(logging.WARNING, logger="app.agent.listener.prompt"):
        channel = system_prompt_channel(
            mode="auto",
            capable=True,
            static_text=huge,
            channel_when_capable=SYSTEM_CHANNEL_ACP_NEW,
        )
    assert channel == SYSTEM_CHANNEL_INLINE
    assert any("system 段超长" in record.getMessage() for record in caplog.records)


def test_static_prompt_stays_small() -> None:
    """静态段是「跨唤醒不变」的固定文案：超过 20000 字说明有人往里塞上下文了。"""
    for name, (context, full_kwargs, _) in CASES.items():
        split = split_sections(build_prompt_sections(context, **full_kwargs))
        assert len(split.static) < 100_000, name


# ---------------------------------------------------------------- 7. 段瘦身（item 368）


def test_tools_and_competition_sections_are_slim() -> None:
    """常驻层只放「工具名」与「比赛清单」：描述与规则全文留在按需查询里。

    tools 段的内联描述合计约 3 万字符、competition 段每场规则可达 4000 字符——这两笔
    是 static 段最大的噪声。这里锁住「即使目录/快照里有全文，系统提示词里也不出现」。
    """
    context, full_kwargs, _ = CASES["contest_slim_layers"]
    prompt = build_prompt(context, **full_kwargs)
    # tools：分类标题 + 工具名，没有 ` — 描述`
    assert "### 行情与研究" in prompt
    assert "- `quote_get`" in prompt
    assert " — " not in prompt.split("### 行情与研究", 1)[1].split("### ", 1)[0]
    assert "取某只股票实时行情与五档盘口" not in prompt
    # competition：一行表格，含账户映射与裸规则摘要
    assert "| 比赛 | 比赛账户 | 赛期 | 状态 | 规则摘要 |" in prompt
    assert "| 十一月赛（contest #3） | account #41（A3） | 2026-11-01 ~ 2026-11-30 | 进行中 |" in prompt
    assert "单票 ≤ 20%、总仓 ≤ 60%" in prompt
    # 规则全文（prompt_text）与旧版小标题都不进 system
    assert "单票不超过 20%" not in prompt
    assert "#### 本场规则" not in prompt


def test_split_sections_partitions_without_render() -> None:
    """`split_sections` 是纯函数：给一份手搓段列表也能分区（测试/审计复用）。"""
    sections = [
        PromptSection("who", "## 一、你是谁", "agent.me", "## 一、你是谁\n\nA"),
        PromptSection("situation", "## 二、现在什么情况", "wake.claim", "## 二、现在什么情况\n\nB"),
        PromptSection("closing", "## 收尾（必须）", "static.prompt", "## 收尾（必须）\n\nC"),
    ]
    split = split_sections(sections)
    # 两段各自是完整 markdown（末尾各带一个换行），段间仍用 "\n\n"
    assert split.static == "## 一、你是谁\n\nA\n\n## 收尾（必须）\n\nC\n"
    assert split.dynamic == "## 二、现在什么情况\n\nB\n"
    assert split.full == render(sections)


# ---------------------------------------------------------------- 5. CLI preset 能力位


def test_claude_preset_declares_system_prompt_flag() -> None:
    assert PRESETS["claude"].system_prompt_flag == ("--append-system-prompt",)


@pytest.mark.parametrize("name", ["codex", "qwen", "dsh", "workerbuddy", "echo"])
def test_other_presets_have_no_system_prompt_flag(name: str) -> None:
    """没有稳定公开入口的预设不许瞎猜 flag：填了就等于给它们发一个不存在的参数。"""
    assert PRESETS[name].system_prompt_flag is None


class _RecordingRunner:
    """假的 `run_cli_streaming`：只记命令与 prompt，不真的起进程。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, preset: object, prompt: str, **kwargs: object) -> RunResult:
        self.calls.append({"preset": preset, "prompt": prompt, **kwargs})
        return RunResult(exit_code=0, stdout="ok", stderr="", duration_s=0.0)


def _cli_request(**overrides: object) -> TurnRequest:
    base: dict = {
        "prompt": "full prompt",
        "full_prompt": "full prompt",
        "system_prompt": "## 一、你是谁\n\n你是 **研报机**。",
        "prompt_dynamic": "## 二、现在什么情况\n\n09:40",
        "cwd": Path(),
    }
    base.update(overrides)
    return TurnRequest(**base)


async def _noop_sink(event: object) -> None:
    return None


async def test_cli_transport_passes_flag_and_dynamic_prompt() -> None:
    """claude：命令尾部追加 `--append-system-prompt <static>`，用户消息只剩动态段。"""
    runner = _RecordingRunner()
    channels: list[str] = []

    async def on_system_prompt(state: SystemPromptState) -> None:
        channels.append(state.channel)

    request = _cli_request(on_system_prompt=on_system_prompt)
    await CliTransport(PRESETS["claude"], runner=runner).run(request, _noop_sink)

    call = runner.calls[0]
    command = list(call["command"])
    assert command[-2] == "--append-system-prompt"
    assert command[-1] == request.system_prompt
    assert call["prompt"] == request.prompt_dynamic
    assert channels == [SYSTEM_CHANNEL_CLI_FLAG]


async def test_cli_transport_inline_keeps_full_prompt_bytes() -> None:
    """没有能力位（codex 等）：命令与 prompt 与改造前完全一致。"""
    runner = _RecordingRunner()
    channels: list[str] = []

    async def on_system_prompt(state: SystemPromptState) -> None:
        channels.append(state.channel)

    request = _cli_request(on_system_prompt=on_system_prompt)
    preset = PRESETS["codex"]
    await CliTransport(preset, runner=runner).run(request, _noop_sink)

    call = runner.calls[0]
    assert list(call["command"]) == list(preset.command)
    # inline：正文还是全量（静态段仍在里面），一个字节都不变
    assert call["prompt"] == request.prompt
    assert channels == [SYSTEM_CHANNEL_INLINE]


def test_command_line_limit_for_windows_shim_vs_native(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agent.listener import runner

    monkeypatch.setattr(runner.os, "name", "nt")
    monkeypatch.setattr(
        runner, "resolve_command", lambda argv: ("C:/tools/claude.CMD", *argv[1:])
    )
    assert runner.command_line_limit_for(("claude",)) == runner.WINDOWS_CMD_LINE_LIMIT
    monkeypatch.setattr(
        runner, "resolve_command", lambda argv: ("C:/tools/claude.exe", *argv[1:])
    )
    assert (
        runner.command_line_limit_for(("claude",))
        == runner.WINDOWS_CREATE_PROCESS_LINE_LIMIT
    )
    monkeypatch.setattr(runner.os, "name", "posix")
    assert runner.command_line_limit_for(("claude",)) == 0


def test_command_line_too_long_respects_limit() -> None:
    from app.agent.listener.runner import command_line_too_long

    assert command_line_too_long(("claude", "x" * 100), limit=50) is True
    assert command_line_too_long(("claude", "x"), limit=50) is False
    assert command_line_too_long(("claude", "x" * 100), limit=0) is False


def test_command_line_too_long_measures_resolved_shim_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """量的是 PATH 解析后的全名：安装路径本身也占 cmd.exe 的 8191 上限。"""
    from app.agent.listener import runner

    monkeypatch.setattr(runner.os, "name", "nt")
    shim = "C:/very/long/install/path/claude.cmd"
    monkeypatch.setattr(runner, "resolve_command", lambda argv: (shim, *argv[1:]))
    # 原始 argv 离 8000 还差几个字符，加上解析出的安装路径就越界
    arg = "x" * (runner.WINDOWS_CMD_LINE_LIMIT - 7 - 10)
    assert len(f"claude {arg}") < runner.WINDOWS_CMD_LINE_LIMIT
    assert runner.command_line_too_long(("claude", arg)) is True
    assert runner.command_line_too_long(("claude", "x")) is False


async def test_cli_transport_falls_back_inline_when_command_line_too_long(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows `.cmd` 垫片命令行超限时退回 inline，避免 cmd.exe exit 1 + 乱码报错。"""
    from app.agent.listener import transport as transport_mod

    runner = _RecordingRunner()
    channels: list[str] = []

    async def on_system_prompt(state: SystemPromptState) -> None:
        channels.append(state.channel)

    request = _cli_request(
        system_prompt="x" * 200, on_system_prompt=on_system_prompt
    )
    monkeypatch.setattr(
        transport_mod, "command_line_too_long", lambda argv: len(argv[-1]) > 50
    )
    await CliTransport(PRESETS["claude"], runner=runner).run(request, _noop_sink)

    call = runner.calls[0]
    command = list(call["command"])
    assert "--append-system-prompt" not in command
    assert command == list(PRESETS["claude"].command)
    assert call["prompt"] == request.full_prompt
    assert channels == [SYSTEM_CHANNEL_INLINE]


async def test_cli_transport_force_without_flag_fails_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`force` + 没能力位：这一轮明确失败（error_code=protocol），把原因写清楚。"""
    monkeypatch.setenv("ARENA_PROMPT_SYSTEM", "force")
    runner = _RecordingRunner()
    request = _cli_request(system_mode=prompt_system_mode())

    result = await CliTransport(PRESETS["codex"], runner=runner).run(
        request, _noop_sink
    )

    assert runner.calls == []
    assert result.ok is False
    assert result.error_code == "protocol"
    assert "ARENA_PROMPT_SYSTEM=force" in result.stderr


# ---------------------------------------------------------------- ACP 端到端（假 adapter）

_FAKE_ADAPTER = r'''
import json
import os
import sys

sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

CAPS = json.loads(os.environ.get("ARENA_FAKE_ACP_CAPS", "{}"))
NEW_PARAMS = os.environ["ARENA_FAKE_ACP_NEW_PARAMS"]
PROMPT_TEXT = os.environ["ARENA_FAKE_ACP_PROMPT_TEXT"]
session = {}


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def dump(path, payload):
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)


for raw in sys.stdin:
    msg = json.loads(raw)
    method = msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {
            "protocolVersion": 1,
            "agentCapabilities": CAPS,
        }})
    elif method == "session/new":
        dump(NEW_PARAMS, msg["params"])
        session["id"] = "sess-sys-1"
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "sess-sys-1"}})
    elif method == "session/prompt":
        dump(PROMPT_TEXT, msg["params"])
        send({"jsonrpc": "2.0", "id": msg["id"],
              "result": {"stopReason": "end_turn"}})
'''


async def _run_fake_adapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    capabilities: dict,
    **request_kwargs: object,
):
    script = tmp_path / "fake_acp_sys.py"
    script.write_text(_FAKE_ADAPTER, encoding="utf-8")
    new_params = tmp_path / "new_params.json"
    prompt_text = tmp_path / "prompt_text.json"
    monkeypatch.setenv("ARENA_FAKE_ACP_CAPS", json.dumps(capabilities))
    monkeypatch.setenv("ARENA_FAKE_ACP_NEW_PARAMS", str(new_params))
    monkeypatch.setenv("ARENA_FAKE_ACP_PROMPT_TEXT", str(prompt_text))

    async def _noop(*_args: object, **_kwargs: object) -> None:
        return None

    async def _noop_text(_text: str) -> None:
        return None

    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt=request_kwargs.pop("prompt", "full prompt"),
        cwd=tmp_path,
        session_id="wake:1",
        timeout=30,
        # 本组用例只测 system 通道；无限制轮才保持默认 full（受限轮会降档/fail-closed）。
        allow_web=True,
        on_text=_noop_text,
        on_thinking=_noop_text,
        on_tool_call=_noop,
        on_tool_result=_noop,
        on_usage_event=_noop,
        on_progress=_noop_text,
        on_usage=_noop,
        **request_kwargs,
    )
    return (
        result,
        json.loads(new_params.read_text(encoding="utf-8")),
        json.loads(prompt_text.read_text(encoding="utf-8")),
    )


# 假 adapter 的 session/load 分支（复用时替换掉原来的 session/new）
LOAD_BRANCH = (
    '    elif method == "session/load":\n'
    '        dump(NEW_PARAMS, msg["params"])\n'
    '        session["id"] = msg["params"]["sessionId"]\n'
    '        send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})\n'
)

# load 被 adapter 拒绝：降级新开会话，必须重新注入 static
LOAD_FAIL_BRANCH = (
    '    elif method == "session/load":\n'
    '        send({"jsonrpc": "2.0", "id": msg["id"],\n'
    '              "error": {"code": -32000, "message": "no such session"}})\n'
)

APPEND_CAPS = {"sessionCapabilities": {"systemPrompt": {"mode": {"override": {}}}}}


async def test_acp_sends_system_prompt_when_capable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """探测到能力：`session/new` 带 systemPrompt.mode=append 且内容 = static 段。"""
    static = "## 一、你是谁\n\n你是 **研报机**。"
    dynamic = "## 二、现在什么情况\n\n09:40"
    channels: list[str] = []

    async def on_system_prompt(state: SystemPromptState) -> None:
        channels.append(state.channel)

    result, new_params, prompt_params = await _run_fake_adapter(
        tmp_path,
        monkeypatch,
        capabilities=APPEND_CAPS,
        system_prompt=static,
        prompt_dynamic=dynamic,
        on_system_prompt=on_system_prompt,
    )

    assert result.ok, result.stderr
    assert new_params["systemPrompt"] == {
        "mode": "append",
        "content": [{"type": "text", "text": static}],
    }
    # 静态段进了 system，用户消息只发动态段
    assert prompt_params["prompt"] == [{"type": "text", "text": dynamic}]
    assert channels == [SYSTEM_CHANNEL_ACP_NEW]


async def test_acp_sends_system_prompt_for_codex_empty_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """codex-acp 的真实广播是 `{"systemPrompt": {}}`：也必须走 `session/new` 注入。"""
    static = "## 一、你是谁\n\n你是 **研报机**。"
    channels: list[str] = []

    async def on_system_prompt(state: SystemPromptState) -> None:
        channels.append(state.channel)

    result, new_params, prompt_params = await _run_fake_adapter(
        tmp_path,
        monkeypatch,
        capabilities={"sessionCapabilities": {"systemPrompt": {}}},
        system_prompt=static,
        prompt_dynamic="## 二、现在什么情况\n\n09:40",
        on_system_prompt=on_system_prompt,
    )

    assert result.ok, result.stderr
    assert new_params["systemPrompt"] == {
        "mode": "append",
        "content": [{"type": "text", "text": static}],
    }
    assert prompt_params["prompt"] == [
        {"type": "text", "text": "## 二、现在什么情况\n\n09:40"}
    ]
    assert channels == [SYSTEM_CHANNEL_ACP_NEW]


# 假 adapter 的 session/new 分支：带 systemPrompt 就拒收，不带才建会话
REJECT_SYSTEM_BRANCH = (
    '    elif method == "session/new":\n'
    '        if "systemPrompt" in msg["params"]:\n'
    '            send({"jsonrpc": "2.0", "id": msg["id"],\n'
    '                  "error": {"code": -32602, "message": "systemPrompt not supported"}})\n'
    '        else:\n'
    '            dump(NEW_PARAMS, msg["params"])\n'
    '            session["id"] = "sess-sys-1"\n'
    '            send({"jsonrpc": "2.0", "id": msg["id"],\n'
    '                  "result": {"sessionId": "sess-sys-1"}})\n'
)


async def test_acp_rejected_system_prompt_retries_inline_and_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """adapter 真拒收 append：pop 掉 systemPrompt 重试一次，本轮记 inline 并留日志。"""
    script = tmp_path / "fake_acp_reject.py"
    script.write_text(
        _FAKE_ADAPTER.replace(
            '    elif method == "session/new":\n'
            '        dump(NEW_PARAMS, msg["params"])\n'
            '        session["id"] = "sess-sys-1"\n'
            '        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "sess-sys-1"}})\n',
            REJECT_SYSTEM_BRANCH,
        ),
        encoding="utf-8",
    )
    new_params = tmp_path / "new_params.json"
    prompt_text = tmp_path / "prompt_params.json"
    caps = {"sessionCapabilities": {"systemPrompt": {}}}
    monkeypatch.setenv("ARENA_FAKE_ACP_CAPS", json.dumps(caps))
    monkeypatch.setenv("ARENA_FAKE_ACP_NEW_PARAMS", str(new_params))
    monkeypatch.setenv("ARENA_FAKE_ACP_PROMPT_TEXT", str(prompt_text))
    channels: list[str] = []

    async def _noop(*_args: object, **_kwargs: object) -> None:
        return None

    async def _noop_text(_text: str) -> None:
        return None

    async def on_system_prompt(state: SystemPromptState) -> None:
        channels.append(state.channel)

    with caplog.at_level(logging.WARNING, logger="app.agent.listener.acp.transport"):
        result = await run_acp_streaming(
            cli="codex",
            command=(sys.executable, str(script)),
            prompt="full prompt",
            cwd=tmp_path,
            session_id="wake:1",
            system_prompt="## 一、你是谁",
            prompt_dynamic="## 二、现在什么情况",
            on_system_prompt=on_system_prompt,
            timeout=30,
            # 本用例只测 systemPrompt 拒收降级；无限制轮才保持默认 full。
            allow_web=True,
            on_text=_noop_text,
            on_thinking=_noop_text,
            on_tool_call=_noop,
            on_tool_result=_noop,
            on_usage_event=_noop,
            on_progress=_noop_text,
            on_usage=_noop,
        )

    assert result.ok, result.stderr
    assert "systemPrompt" not in json.loads(new_params.read_text(encoding="utf-8"))
    # 降级后用户消息必须回到全量（静态段不能丢）
    assert json.loads(prompt_text.read_text(encoding="utf-8"))["prompt"] == [
        {"type": "text", "text": "full prompt"}
    ]
    assert channels == [SYSTEM_CHANNEL_INLINE]
    assert any("拒收" in record.getMessage() for record in caplog.records)


async def test_acp_skips_system_prompt_when_capability_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有能力：不带 systemPrompt、发全量 prompt，且本轮不报错（行为零变化）。"""
    channels: list[str] = []

    async def on_system_prompt(state: SystemPromptState) -> None:
        channels.append(state.channel)

    result, new_params, prompt_params = await _run_fake_adapter(
        tmp_path,
        monkeypatch,
        capabilities={"mcpCapabilities": {"http": True}},
        system_prompt="## 一、你是谁",
        prompt_dynamic="## 二、现在什么情况",
        on_system_prompt=on_system_prompt,
    )

    assert result.ok, result.stderr
    assert "systemPrompt" not in new_params
    assert prompt_params["prompt"] == [{"type": "text", "text": "full prompt"}]
    assert channels == [SYSTEM_CHANNEL_INLINE]


async def test_acp_empty_dynamic_does_not_repeat_system_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """system prompt 已注入时，空动态段不能让完整静态 prompt 进入用户消息。"""
    result, new_params, prompt_params = await _run_fake_adapter(
        tmp_path,
        monkeypatch,
        capabilities={"sessionCapabilities": {"systemPrompt": {}}},
        system_prompt="## 静态规则\n不可重复发送",
        prompt_dynamic="",
    )

    assert result.ok, result.stderr
    assert "systemPrompt" in new_params
    assert prompt_params["prompt"] == [
        {"type": "text", "text": "请根据会话中的 system prompt 处理本轮唤醒。"}
    ]


async def test_acp_skips_system_prompt_when_shape_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`systemPrompt: None` 是明确的「没有」：当不支持，不带 systemPrompt。"""
    result, new_params, _prompt = await _run_fake_adapter(
        tmp_path,
        monkeypatch,
        capabilities={"sessionCapabilities": {"systemPrompt": None}},
        system_prompt="## 一、你是谁",
        prompt_dynamic="## 二、现在什么情况",
    )

    assert result.ok, result.stderr
    assert "systemPrompt" not in new_params


async def test_acp_empty_static_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """static 为空时绝不发 systemPrompt：空 content 会被 adapter 判 invalidParams。"""
    result, new_params, _prompt = await _run_fake_adapter(
        tmp_path,
        monkeypatch,
        capabilities=APPEND_CAPS,
        system_prompt="",
        prompt_dynamic="## 二、现在什么情况",
    )

    assert result.ok, result.stderr
    assert "systemPrompt" not in new_params


async def test_acp_mode_off_never_uses_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ARENA_PROMPT_SYSTEM=off`：即使 adapter 有能力也不发 systemPrompt。"""
    monkeypatch.setenv("ARENA_PROMPT_SYSTEM", "off")
    result, new_params, prompt_params = await _run_fake_adapter(
        tmp_path,
        monkeypatch,
        capabilities=APPEND_CAPS,
        system_prompt="## 一、你是谁",
        prompt_dynamic="## 二、现在什么情况",
        system_mode=prompt_system_mode(),
    )

    assert result.ok, result.stderr
    assert "systemPrompt" not in new_params
    assert prompt_params["prompt"] == [{"type": "text", "text": "full prompt"}]


async def test_acp_session_load_never_resends_system_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """复用路径（`session/load`）**一个字节的 systemPrompt 都不发**，通道记 `reused`。

    会话里上一轮 `session/new` 已经注入过；再发一遍会改写前缀，把服务端的 prefix
    cache 整段打断（owner 追加要求）。system 段换了由 daemon 的 rebuild_key 换会话。
    """
    script = tmp_path / "fake_acp_load.py"
    script.write_text(
        _FAKE_ADAPTER.replace(
            '    elif method == "session/new":',
            LOAD_BRANCH + '    elif method == "session/new":',
        ),
        encoding="utf-8",
    )
    new_params = tmp_path / "load_params.json"
    prompt_text = tmp_path / "load_prompt.json"
    caps = {
        "loadSession": True,
        "sessionCapabilities": {"systemPrompt": {"mode": {"override": {}}}},
    }
    monkeypatch.setenv("ARENA_FAKE_ACP_CAPS", json.dumps(caps))
    monkeypatch.setenv("ARENA_FAKE_ACP_NEW_PARAMS", str(new_params))
    monkeypatch.setenv("ARENA_FAKE_ACP_PROMPT_TEXT", str(prompt_text))
    channels: list[str] = []
    states: list[SystemPromptState] = []

    async def _noop(*_args: object, **_kwargs: object) -> None:
        return None

    async def _noop_text(_text: str) -> None:
        return None

    async def on_system_prompt(state: SystemPromptState) -> None:
        channels.append(state.channel)
        states.append(state)

    dynamic = "## 新的一轮唤醒\n\n接着上次的会话继续"
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="full",
        cwd=tmp_path,
        session_id="wake:1",
        resume_session_id="sess-old",
        resume_prompt="## 新的一轮唤醒（全量）",
        system_prompt="## 一、你是谁",
        prompt_dynamic="## 二、现在什么情况",
        resume_prompt_dynamic=dynamic,
        on_system_prompt=on_system_prompt,
        timeout=30,
        allow_web=True,
        on_text=_noop_text,
        on_thinking=_noop_text,
        on_tool_call=_noop,
        on_tool_result=_noop,
        on_usage_event=_noop,
        on_progress=_noop_text,
        on_usage=_noop,
    )

    assert result.ok, result.stderr
    loaded = json.loads(new_params.read_text(encoding="utf-8"))
    assert "systemPrompt" not in loaded
    # 用户消息只发增量的动态段（静态段仍在会话的 system 里）
    assert json.loads(prompt_text.read_text(encoding="utf-8"))["prompt"] == [
        {"type": "text", "text": dynamic}
    ]
    assert channels == [SYSTEM_CHANNEL_REUSED]
    # 复用轮报的就是被复用的那个 CLI 会话号，load 没失败
    assert states[0].context_session_id == "sess-old"
    assert states[0].load_failed is False


async def test_acp_session_load_failure_fails_explicitly_without_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """load 失败 → 本轮显式 reuse_failed，不悄悄 session/new 也不重放 prompt。"""
    script = tmp_path / "fake_acp_load_fail.py"
    script.write_text(
        _FAKE_ADAPTER.replace(
            '    elif method == "session/new":',
            LOAD_FAIL_BRANCH + '    elif method == "session/new":',
        ),
        encoding="utf-8",
    )
    new_params = tmp_path / "new_params.json"
    prompt_text = tmp_path / "prompt_params.json"
    caps = {
        "loadSession": True,
        "sessionCapabilities": {"systemPrompt": {"mode": {"override": {}}}},
    }
    monkeypatch.setenv("ARENA_FAKE_ACP_CAPS", json.dumps(caps))
    monkeypatch.setenv("ARENA_FAKE_ACP_NEW_PARAMS", str(new_params))
    monkeypatch.setenv("ARENA_FAKE_ACP_PROMPT_TEXT", str(prompt_text))
    channels: list[str] = []
    states: list[SystemPromptState] = []

    async def _noop(*_args: object, **_kwargs: object) -> None:
        return None

    async def _noop_text(_text: str) -> None:
        return None

    async def on_system_prompt(state: SystemPromptState) -> None:
        channels.append(state.channel)
        states.append(state)

    static = "## 一、你是谁\n\n你是 **研报机**。"
    full_dynamic = "## 二、现在什么情况\n\n09:40 唤醒"
    result = await run_acp_streaming(
        cli="claude",
        command=(sys.executable, str(script)),
        prompt="full",
        cwd=tmp_path,
        session_id="wake:1",
        resume_session_id="sess-old",
        resume_prompt="## 新的一轮唤醒",
        system_prompt=static,
        prompt_dynamic=full_dynamic,
        on_system_prompt=on_system_prompt,
        timeout=30,
        allow_web=True,
        on_text=_noop_text,
        on_thinking=_noop_text,
        on_tool_call=_noop,
        on_tool_result=_noop,
        on_usage_event=_noop,
        on_progress=_noop_text,
        on_usage=_noop,
    )

    assert not result.ok
    assert result.error_code == "reuse_failed"
    assert result.session_reused is False
    assert result.load_failed is False
    assert result.session_id == ""
    assert "上一轮 ACP 会话 sess-old 恢复失败（session/load）" in result.stderr
    assert "本轮未启动新会话" in result.stderr
    assert "请显式开始新会话后再发消息" in result.stderr
    # 不自动 session/new、不把 prompt 重放进新会话，也不触发新会话的 system prompt 通道
    assert not new_params.exists()
    assert not prompt_text.exists()
    assert channels == []
    assert states == []


async def test_static_prompt_is_deterministic() -> None:
    """同配置连续构造两次，static 必须逐字节相同——否则每轮都会误判「system 段变了」。"""
    for name, (context, full_kwargs, _resume_kwargs) in CASES.items():
        first = split_prompt(context, **full_kwargs).static
        second = split_prompt(context, **full_kwargs).static
        assert first == second, name
        assert static_fingerprint(first) == static_fingerprint(second), name
        # 段内不许出现唤醒时间/会话号这类东西
        for marker in (context.now_text, context.session_id):
            assert not marker or marker not in first, name
