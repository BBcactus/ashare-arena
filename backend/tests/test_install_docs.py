"""按引擎的 install.md 渲染（S5）：每个引擎都要给出 MCP 配置与 listener 命令。"""
from __future__ import annotations

import pytest

from app.identity.api.install_docs import ENGINES, render_install_md


@pytest.mark.parametrize("engine", list(ENGINES))
def test_every_engine_renders_mcp_and_listener(engine: str) -> None:
    text = render_install_md("http://arena.local", engine)  # type: ignore[arg-type]
    assert "http://arena.local/mcp" in text
    assert "Authorization" in text
    assert "app.agent.api.mcp_server" not in text  # 用户不需要本机源码跑 stdio
    assert f"--cli {engine}" in text
    assert "room_context" in text  # 群聊里被 @ 唤醒的上下文
    assert "http://arena.local/api/v1/pairing/exchange" in text


def test_codex_uses_remote_url_and_toml() -> None:
    text = render_install_md("http://arena.local", "codex")
    assert "[mcp_servers.ashare-arena]" in text
    assert 'url = "http://arena.local/mcp"' in text
    assert '"mcpServers"' not in text


def test_claude_and_qwen_share_remote_http_shape() -> None:
    for engine in ("claude", "qwen"):
        text = render_install_md("http://arena.local", engine)  # type: ignore[arg-type]
        assert '"mcpServers"' in text
        assert '"type": "http"' in text
        assert '"url": "http://arena.local/mcp"' in text
