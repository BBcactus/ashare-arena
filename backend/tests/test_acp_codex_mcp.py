"""codex 同名 MCP 的改名避让（`listener/acp/codex_mcp.py`）。

背景（2026-11-25 反馈 #6）：codex 的配置里已经有同名 MCP 时，codex 会把 `session/new`
传来的那一份整个丢掉，只回一句 `[codex-acp] MCP server ashare-arena was not started,
because the Codex config already defines an MCP server with this name.`，agent 这轮就
没有交易/行情工具。改名后照传，凭据跟着新名字走。

全部用例走构造的 `config.toml`，不碰真实 `~/.codex`。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from app.agent.listener.acp import arena_mcp_servers, run_acp_streaming
from app.agent.listener.acp.codex_mcp import (
    avoid_mcp_name_conflict,
    codex_config_path,
    codex_mcp_server_names,
)


def _write_config(home: Path, body: str) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    path = home / "config.toml"
    path.write_text(body, encoding="utf-8")
    return path


def _servers() -> list[dict]:
    return arena_mcp_servers("http://127.0.0.1:8700", api_key="k-1", session_id="run-9")


def test_conflict_renames_our_server_and_keeps_headers(tmp_path: Path) -> None:
    _write_config(
        tmp_path,
        '[mcp_servers.ashare-arena]\ncommand = "npx"\nargs = ["arena-mcp"]\n',
    )

    servers, notice = avoid_mcp_name_conflict(_servers(), cli="codex", home=tmp_path)

    assert [server["name"] for server in servers] == ["ashare-arena-agent"]
    # 凭据跟着改名走：换名字只为避让，不能把 headers 丢了
    assert servers[0]["headers"] == [
        {"name": "Authorization", "value": "Bearer k-1"},
        {"name": "X-Arena-Session", "value": "run-9"},
    ]
    assert notice == "检测到 codex 自带同名 MCP ashare-arena，本轮改用 ashare-arena-agent 以带上本 agent 的凭据"


def test_no_conflict_keeps_servers_untouched(tmp_path: Path) -> None:
    _write_config(tmp_path, '[mcp_servers.other]\ncommand = "other-mcp"\n')

    servers, notice = avoid_mcp_name_conflict(_servers(), cli="codex", home=tmp_path)

    assert servers == _servers()
    assert notice == ""


def test_renamed_name_also_taken_drops_server_with_notice(tmp_path: Path) -> None:
    _write_config(
        tmp_path,
        '[mcp_servers.ashare-arena]\ncommand = "a"\n\n[mcp_servers.ashare-arena-agent]\ncommand = "b"\n',
    )

    servers, notice = avoid_mcp_name_conflict(_servers(), cli="codex", home=tmp_path)

    assert servers == []
    assert notice == "检测到 codex 自带同名 MCP（ashare-arena、ashare-arena-agent），本轮不挂竞技场工具"


def test_unreadable_config_is_treated_as_no_conflict(tmp_path: Path) -> None:
    """没有文件 / TOML 语法错 / 没有 tomllib，一律按无冲突：绝不能挡掉本轮对话。"""
    missing = tmp_path / "missing"
    assert avoid_mcp_name_conflict(_servers(), cli="codex", home=missing) == (_servers(), "")
    assert codex_mcp_server_names(missing) is None

    broken = tmp_path / "broken"
    _write_config(broken, "[mcp_servers.ashare-arena\ncommand = 'x'\n")
    assert codex_mcp_server_names(broken) is None
    assert avoid_mcp_name_conflict(_servers(), cli="codex", home=broken) == (_servers(), "")

    no_toml = tmp_path / "no-toml"
    _write_config(no_toml, "[mcp_servers.ashare-arena]\n")
    original = sys.modules.get("tomllib")
    sys.modules["tomllib"] = None  # type: ignore[assignment]
    try:
        assert codex_mcp_server_names(no_toml) is None
        assert avoid_mcp_name_conflict(_servers(), cli="codex", home=no_toml) == (_servers(), "")
    finally:
        if original is None:
            sys.modules.pop("tomllib", None)
        else:
            sys.modules["tomllib"] = original


def test_claude_never_renames(tmp_path: Path) -> None:
    """只有 codex 会因同名丢掉 server；claude 那边改名反而会让工具挂不上。"""
    _write_config(tmp_path, '[mcp_servers.ashare-arena]\ncommand = "npx"\n')

    assert avoid_mcp_name_conflict(_servers(), cli="claude", home=tmp_path) == (_servers(), "")


def test_config_path_honours_codex_home(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    assert codex_config_path() == tmp_path / "codex" / "config.toml"
    assert codex_config_path(tmp_path / "explicit") == tmp_path / "explicit" / "config.toml"


# ---------------------------------------------------------------- 接线：起会话前改名

_FAKE_ADAPTER = r'''
import json
import os
import sys

sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


for raw in sys.stdin:
    msg = json.loads(raw)
    method = msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"mcpCapabilities": {"http": True}},
        }})
    elif method == "session/new":
        # 把真正收到的 mcpServers 落盘：断言改名发生在 session/new 之前
        with open(os.environ["ACP_DUMP"], "w", encoding="utf-8") as handle:
            json.dump(msg["params"].get("mcpServers"), handle, ensure_ascii=False)
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "sess-1"}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"stopReason": "end_turn"}})
'''


async def _append(bucket: list, value) -> None:
    bucket.append(value)


async def _run_with_codex_home(
    tmp_path: Path, home: Path, monkeypatch
) -> tuple[list[str], list]:
    # 读配置的是**本进程**（listener 自己），所以 CODEX_HOME 也得在本进程生效，
    # 只塞给子进程会让断言读到真实的 ~/.codex
    monkeypatch.setenv("CODEX_HOME", str(home))
    script = tmp_path / "fake_acp.py"
    script.write_text(_FAKE_ADAPTER, encoding="utf-8")
    dump = tmp_path / "mcp.json"
    progress: list[str] = []

    result = await run_acp_streaming(
        cli="codex",
        command=(sys.executable, str(script)),
        prompt="看一下 600000",
        cwd=tmp_path,
        mcp_servers=_servers(),
        env={"ACP_DUMP": str(dump), "CODEX_HOME": str(home)},
        timeout=30,
        # 本组用例只测 MCP 改名/装配；无限制轮才保持默认 full（受限轮会降档/fail-closed）。
        allow_web=True,
        on_progress=lambda message: _append(progress, message),
    )

    assert result.ok, result.stderr
    return progress, json.loads(dump.read_text(encoding="utf-8"))


async def test_session_uses_renamed_server_when_codex_config_collides(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "codex"
    _write_config(home, '[mcp_servers.ashare-arena]\ncommand = "npx"\n')

    progress, sent = await _run_with_codex_home(tmp_path, home, monkeypatch)

    assert [server["name"] for server in sent] == ["ashare-arena-agent"]
    assert sent[0]["headers"][0] == {"name": "Authorization", "value": "Bearer k-1"}
    assert any("本轮改用 ashare-arena-agent" in message for message in progress)


async def test_session_keeps_server_name_without_collision(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "codex"
    home.mkdir()
    (home / "config.toml").write_text('[mcp_servers.other]\ncommand = "x"\n', encoding="utf-8")

    progress, sent = await _run_with_codex_home(tmp_path, home, monkeypatch)

    assert [server["name"] for server in sent] == ["ashare-arena"]
    assert not any("本轮改用" in message for message in progress)
