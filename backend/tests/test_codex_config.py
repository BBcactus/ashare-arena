"""codex 配置片段的渲染（item 204）。

片段是给人**粘进自己的** `~/.codex/config.toml` 的，所以这里的断言都在守两条线：
平台给的名字/URL 一条不改，key 一个字节不落。
"""

from __future__ import annotations

from app.agent.listener.codex_config import (
    CODEX_KEY_ENV,
    render_codex_toml_snippet,
)

SERVERS = [
    {
        "name": "ashare-arena",
        "url": "http://127.0.0.1:8700/mcp",
        "headers_hint": [
            "Authorization: Bearer <本机凭据>",
            "X-Arena-Session: <会话 ID>",
        ],
    }
]


def test_snippet_uses_bootstrap_name_url_and_env_var() -> None:
    text = render_codex_toml_snippet(SERVERS, key_path="/home/u/.arena-runs/agent-7/api-key")
    assert "[mcp_servers.ashare-arena]" in text
    assert 'url = "http://127.0.0.1:8700/mcp"' in text
    assert f'bearer_token_env_var = "{CODEX_KEY_ENV}"' in text
    # 会话头写进来也复制不过去（每轮会话 ID 不同），只作为注释提醒
    assert "X-Arena-Session" in text
    assert "listener 起会话时注入" in text


def test_snippet_never_contains_a_key_or_a_bearer_value() -> None:
    text = render_codex_toml_snippet(SERVERS, key_path="/k/api-key")
    assert "Bearer <本机凭据>" not in text
    assert "Authorization = " not in text
    # 只给「去哪拿」：本机 key 文件路径与环境变量导出提示
    assert "/k/api-key" in text
    assert f"$env:{CODEX_KEY_ENV}" in text
    assert "export " + CODEX_KEY_ENV in text


def test_snippet_renames_on_collision_like_the_runtime() -> None:
    """撞名规则与运行期避让同一份（`mcp_names.RENAME_SUFFIX`），不另造规则。"""
    text = render_codex_toml_snippet(
        SERVERS, key_path="/k/api-key", taken={"ashare-arena"}
    )
    assert "[mcp_servers.ashare-arena-agent]" in text
    assert "[mcp_servers.ashare-arena]\n" not in text


def test_snippet_skips_entries_without_url() -> None:
    text = render_codex_toml_snippet(
        [{"name": "broken", "url": ""}, *SERVERS], key_path="/k/api-key"
    )
    assert "broken" not in text
    assert "ashare-arena" in text
