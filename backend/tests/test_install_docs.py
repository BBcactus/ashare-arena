"""按引擎的 install.md 渲染（S5）：每个引擎都要给出 MCP 配置与 listener 命令。"""
from __future__ import annotations

import pytest

from app.identity.api.install_docs import ENGINES, render_install_md


@pytest.mark.parametrize("engine", list(ENGINES))
def test_every_engine_renders_mcp_and_listener(engine: str) -> None:
    text = render_install_md("http://arena.local", engine)  # type: ignore[arg-type]
    assert "app.agent.api.mcp_server" in text
    assert "ARENA_API_KEY" in text
    assert f"--cli {engine}" in text
    assert "room_context" in text  # 群聊里被 @ 唤醒的上下文
    assert "http://arena.local/api/v1/pairing/exchange" in text


def test_codex_uses_cli_subcommand_and_toml() -> None:
    text = render_install_md("http://arena.local", "codex")
    assert "codex mcp add ashare-arena" in text
    assert "[mcp_servers.ashare-arena]" in text
    assert '"mcpServers"' not in text


def test_claude_and_qwen_share_json_shape() -> None:
    for engine in ("claude", "qwen"):
        assert '"mcpServers"' in render_install_md("http://arena.local", engine)  # type: ignore[arg-type]
